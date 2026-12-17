"""Clean-room tests for repo registration, Kanban DAG creation, holdout barrier, and PR gate."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import unittest
import warnings
from pathlib import Path
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))


# AI Verification-focused suite: the Mechanical Verification gate is stubbed to `skipped` (covered in tests/test_mechanical_verify_gate.py).
from tests._mechanical_verify import start_legacy_gate_stub, stop_legacy_gate_stub

setUpModule, tearDownModule = start_legacy_gate_stub, stop_legacy_gate_stub

class TestOrchestratorAndRepos(unittest.TestCase):
    def test_normalize_repo(self):
        from factonio.repos import normalize_repo

        self.assertEqual(normalize_repo("tozes/factonio"), ("tozes/factonio", "tozes-factonio"))
        self.assertEqual(normalize_repo("https://github.com/Acme/My_App.git"), ("Acme/My_App", "acme-my-app"))
        self.assertEqual(normalize_repo("git@github.com:org/repo.git"), ("org/repo", "org-repo"))
        self.assertEqual(normalize_repo("org/repo.git"), ("org/repo", "org-repo"))
        self.assertEqual(normalize_repo("org/a.git.git"), ("org/a.git", "org-a-git"))
        for bad in ("not-a-repo", "org/..git", "org/repo.git\n", " org/repo"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                normalize_repo(bad)

    def test_get_repo_resolves_every_canonical_spelling(self):
        from factonio.config.config import get_repo
        from factonio.repos import add_repo

        with isolated_hermes_home(stores=True) as home:
            (home / "dev" / "sample" / ".git").mkdir(parents=True)
            add_repo("acme/sample", local_path=str(home / "dev" / "sample"), clone=False, inspect_remote=False)
            for spec in ("acme-sample", " ACME/sample ", "https://github.com/acme/sample", "acme/sample.git",
                         "git@github.com:Acme/Sample.git"):
                with self.subTest(spec=spec):
                    self.assertEqual(get_repo(spec)["slug"], "acme-sample")
            for spec in ("", "acme/other", "https://example.com/acme/sample", "acme/sample\x00", "x"):
                with self.subTest(miss=spec):
                    self.assertIsNone(get_repo(spec))

    def test_workstream_and_isolated_verification_information_barrier(self):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing
        from factonio.orchestrator import spawn_build_card, spawn_verification_pair, start_workstream
        from factonio.repos import add_repo

        with isolated_hermes_home(stores=True) as home:
            local_repo = home / "dev" / "sample"
            local_repo.mkdir(parents=True)
            (local_repo / ".git").mkdir()

            added = add_repo(
                "acme/sample",
                local_path=str(local_repo),
                clone=False,
                inspect_remote=False,
            )
            self.assertTrue(added["ok"])
            self.assertEqual(added["repo"]["merge_policy"], "ask")

            # 1. Start feature -> Definition card with goal_mode=True
            started = start_workstream(
                "acme/sample",
                "Add rate limiting to POST /v1/events",
                mode="feature",
                issue_number=42,
                session_id="sess_abc",
            )
            self.assertEqual(started["phase"], "define")
            self.assertEqual(started["workstream"], "acme-sample-i42")
            self.assertTrue(Path(started["holdout_dir"]).is_dir())

            # 2. Spawn implementation unit -> never references holdout
            impl = spawn_build_card(
                "acme/sample",
                started["workstream"],
                "Implement token bucket middleware",
                "Add per-key token bucket in src/ratelimit.py",
                parents=[started["task_id"]],
                session_id="sess_abc",
            )

            # 3. Spawn parallel isolated verification pair
            ver = spawn_verification_pair(
                "acme/sample",
                started["workstream"],
                pr_number=7,
                impl_card_id=impl["task_id"],
                head_sha="deadbeef" * 5,
                run_hint="pytest -q",
                session_id="sess_abc",
            )

            with connect_closing() as conn:
                def_task = kb.get_task(conn, started["task_id"])
                impl_task = kb.get_task(conn, impl["task_id"])
                diff_task = kb.get_task(conn, ver["verify_code_task_id"])
                bb_task = kb.get_task(conn, ver["verify_behavior_task_id"])

            assert def_task and impl_task and diff_task and bb_task
            self.assertTrue(def_task.goal_mode)
            self.assertEqual(def_task.skills, ["factonio:define"])
            self.assertEqual(impl_task.skills, ["factonio:build"])
            self.assertEqual(diff_task.skills, ["factonio:verify-code"])
            self.assertEqual(bb_task.skills, ["factonio:verify-behavior"])

            # Strict information barrier assertions:
            # - Code Check body MUST NOT contain the holdout directory path
            self.assertNotIn(started["holdout_dir"], diff_task.body or "")
            # - Implementation body MUST NOT contain the holdout directory path
            self.assertNotIn(started["holdout_dir"], impl_task.body or "")
            # - Behavior Check body MUST contain holdout dir AND forbid reading git diff
            self.assertIn(started["holdout_dir"], bb_task.body or "")
            self.assertIn("NEVER run `git diff`", bb_task.body or "")

            # Auto-subscribe + Thread Cards assertions: every created card must subscribe
            # the calling session for notify+wake and resolve parent edges via task_links.
            self.assertTrue(started["subscribed"])
            self.assertTrue(impl["subscribed"])
            self.assertTrue(ver["subscribed"])
            from hermes_cli import kanban_db_notify as kbn
            from factonio.orchestrator import workstream_status

            with connect_closing() as conn:
                for tid in (started["task_id"], impl["task_id"], ver["verify_code_task_id"], ver["verify_behavior_task_id"]):
                    subs = kbn.list_notify_subs(conn, tid)
                    self.assertTrue(
                        any(s["chat_id"] == "sess_abc" and s["delivery_mode"] == "notify+wake" for s in subs),
                        f"Missing notify+wake subscription for {tid}: {subs}",
                    )
            ws = workstream_status(session_id="sess_abc")
            by_id = {c["id"]: c for c in ws["cards"]}
            self.assertEqual(len(by_id), 4)
            self.assertIn(started["task_id"], by_id[impl["task_id"]]["parents"])
            self.assertIn(impl["task_id"], by_id[ver["verify_code_task_id"]]["parents"])
            self.assertIn(impl["task_id"], by_id[ver["verify_behavior_task_id"]]["parents"])

    def test_phase_cards_store_resolved_reasoning_effort(self):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing
        from factonio.config.config import list_repos, save_repos_store
        from factonio.orchestrator import spawn_build_card, spawn_design_card, start_workstream
        from factonio.repos import add_repo

        with isolated_hermes_home(stores=True) as home:
            local_repo = home / "dev" / "eff"
            (local_repo / ".git").mkdir(parents=True)
            add_repo("acme/eff", local_path=str(local_repo), clone=False, inspect_remote=False)
            (home / "config.yaml").write_text(
                "auxiliary:\n  factonio_design:\n    reasoning_effort: ' XHigh '\n"
                "  factonio_build:\n    reasoning_effort: none\n  factonio_define:\n    reasoning_effort: fast\n",
                encoding="utf-8",
            )
            define = start_workstream("acme/eff", "Define with an invalid effort", session_id="s")
            direct = start_workstream("acme/eff", "Quick fix", mode="quick", session_id="s")
            design = spawn_design_card("acme/eff", define["workstream"], title="UI", brief="b", session_id="s")
            build = spawn_build_card("acme/eff", define["workstream"], "Unit", "Body", session_id="s")
            repos = list_repos()
            repos["acme-eff"]["models"] = {"build": {"model": "repo-build", "reasoning_effort": "low"}}
            save_repos_store(repos)
            skip = start_workstream("acme/eff", "Skip define", skip_define=True, session_id="s")
            with connect_closing() as conn:
                stored = {name: kb.get_task(conn, res["task_id"]).reasoning_effort
                          for name, res in (("define", define), ("quick", direct), ("design", design),
                                            ("build", build), ("skip", skip))}
            self.assertEqual(stored, {"define": None, "quick": "none", "design": "xhigh", "build": "none",
                                      "skip": "low"})
            self.assertEqual((define["model"]["reasoning_effort"], define["model"]["reasoning_effort_source"]),
                             (None, "invalid"))
            self.assertEqual((design["model"]["reasoning_effort"], design["model"]["reasoning_effort_source"]),
                             ("xhigh", "auxiliary.factonio_design"))
            self.assertEqual((skip["model"]["model"], skip["model"]["reasoning_effort_source"]),
                             ("repo-build", "repo:acme-eff.models.build"))

    def test_phase_1b_design_provider_fallback_and_artifact_linkage(self):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing
        from factonio.metrics import classify_phase
        from factonio.orchestrator import (
            design_dir_path,
            spawn_design_card,
            spawn_build_card,
            spawn_verification_pair,
            start_workstream,
        )
        from factonio.repos import add_repo

        with isolated_hermes_home(stores=True) as home:
            local_repo = home / "dev" / "uiapp"
            local_repo.mkdir(parents=True)
            (local_repo / ".git").mkdir()

            add_repo("acme/uiapp", local_path=str(local_repo), clone=False, inspect_remote=False)
            started = start_workstream(
                "acme/uiapp",
                "Redesign the dashboard cards and sidebar layout",
                mode="feature",
                issue_number=9,
                session_id="sess_ui",
            )
            workstream = started["workstream"]

            # 1. design_provider=off skips cleanly
            skipped = spawn_design_card("acme/uiapp", workstream, provider="off", session_id="sess_ui")
            self.assertFalse(skipped["ok"])
            self.assertTrue(skipped["skipped"])

            # 2. Strict claude-design fails fast when the claude CLI is not on PATH
            real_which = shutil.which

            def which_claude(path):
                return lambda name, *a, **k: path if name == "claude" else real_which(name, *a, **k)

            with mock.patch("shutil.which", side_effect=which_claude(None)):
                with self.assertRaises(ValueError) as ctx:
                    spawn_design_card("acme/uiapp", workstream, provider="claude-design", session_id="sess_ui")
            self.assertIn("`claude` CLI on PATH", str(ctx.exception))
            self.assertNotIn("credentials", str(ctx.exception))

            # 3. Legacy auto resolves to pure-Hermes prototyping without probing claude
            with mock.patch("factonio.config.config.detect_claude_design_support") as probe:
                auto_res = spawn_design_card(
                    "acme/uiapp",
                    workstream,
                    title="Dashboard redesign",
                    brief="Clean card density and dark theme parity.",
                    provider="auto",
                    parents=[started["task_id"]],
                    session_id="sess_ui",
                )
            probe.assert_not_called()
            self.assertTrue(auto_res["ok"])
            self.assertTrue(auto_res["subscribed"])
            self.assertEqual(auto_res["design_provider"]["effective"], "hermes")

            # 4. Explicit claude-design only needs the claude binary on PATH (no credential files)
            with mock.patch("shutil.which", side_effect=which_claude("/usr/local/bin/claude")):
                cd_res = spawn_design_card(
                    "acme/uiapp",
                    workstream,
                    title="Claude Design pass",
                    provider="claude-design",
                    session_id="sess_ui",
                )
            self.assertTrue(cd_res["ok"])
            self.assertEqual(cd_res["design_provider"]["effective"], "claude-design")

            # 5. Once design/ has artifacts, Implement and Verification cards auto-link it without leaking holdout/
            ddir = design_dir_path(workstream)
            (ddir / "DESIGN.md").write_text("# Approved Design\n", encoding="utf-8")

            impl = spawn_build_card(
                "acme/uiapp",
                workstream,
                "Implement refreshed dashboard",
                "Apply approved design tokens.",
                parents=[cd_res["task_id"]],
                session_id="sess_ui",
            )
            ver = spawn_verification_pair(
                "acme/uiapp",
                workstream,
                pr_number=3,
                impl_card_id=impl["task_id"],
                session_id="sess_ui",
            )

            with connect_closing() as conn:
                des_task = kb.get_task(conn, cd_res["task_id"])
                imp_task = kb.get_task(conn, impl["task_id"])
                diff_task = kb.get_task(conn, ver["verify_code_task_id"])
                bb_task = kb.get_task(conn, ver["verify_behavior_task_id"])

            assert des_task and imp_task and diff_task and bb_task
            self.assertTrue(des_task.goal_mode)
            self.assertEqual(des_task.skills, ["factonio:design"])
            self.assertEqual(classify_phase({"skills": des_task.skills, "title": des_task.title}), "design")
            self.assertNotIn(started["holdout_dir"], des_task.body or "")
            instructions = (des_task.body or "").split("## Instructions\n", 1)[1]
            with connect_closing() as conn:
                hermes_body = (kb.get_task(conn, auto_res["task_id"]).body or "").split("## Instructions\n", 1)[1]
            for body in (instructions, hermes_body):
                for needle in ("smallest faithful design", "without guessing a material UX decision",
                               "scale it to visual impact and uncertainty", f"binding `{ddir}/DESIGN.md`",
                               "changed interactions", "meaningful states", "responsive and accessibility behavior",
                               "design system fit", "owner constraints and measurements",
                               "Acceptance Criteria -> Behavior Map", "desktop and narrow for responsive UI",
                               "checked and not-checked states", "`needs_input`",
                               "Do not edit repository production code or open a PR from this card."):
                    self.assertIn(needle, body)
                for ritual in ("Lock the Flow first", "Component Decision", "Feature Word List", "State Matrix"):
                    self.assertNotIn(ritual, body)
                self.assertNotIn("holdout", body)
            # Only the external Claude Design Session gets a brief file; pure Hermes reads the Card.
            self.assertIn(f"`{ddir}/.design-brief.md`", instructions)
            self.assertIn("`claude.ai/artifact/<id>`", instructions)
            self.assertNotIn(".design-brief.md", hermes_body)
            self.assertNotIn("claude.ai/artifact", hermes_body)
            self.assertIn("write no separate brief file", hermes_body)
            self.assertIn("Do not search for or read any `holdout/` files.", des_task.body or "")
            self.assertIn(str(ddir), imp_task.body or "")
            self.assertNotIn(started["holdout_dir"], imp_task.body or "")
            self.assertIn(str(ddir), diff_task.body or "")
            self.assertNotIn(started["holdout_dir"], diff_task.body or "")
            self.assertIn(str(ddir), bb_task.body or "")
            self.assertIn(started["holdout_dir"], bb_task.body or "")

    def test_pr_gate_and_merge_refuse_red_or_stale_head(self):
        from factonio.repos import inspect_pr_gate, merge_pr

        def _graphql(conclusion: str) -> str:
            pr = {
                "number": 12,
                "url": "https://github.com/acme/sample/pull/12",
                "title": "Add retries",
                "state": "OPEN",
                "isDraft": False,
                "headRefName": "feat/retries",
                "headRefOid": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                "baseRefName": "main",
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN",
                "reviewDecision": "APPROVED",
                "reviewThreads": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []},
                "commits": {"nodes": [{"commit": {"oid": "a" * 40, "statusCheckRollup": {
                    "state": conclusion,
                    "contexts": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": [{"__typename": "CheckRun", "name": "ci", "status": "COMPLETED", "conclusion": conclusion}],
                    },
                }}}]},
            }
            return json.dumps({"data": {"repository": {"pullRequest": pr}}})

        green_payload = _graphql("SUCCESS")
        red_payload = _graphql("FAILURE")
        merged_readback = json.dumps({"state": "MERGED", "mergedAt": "2026-11-25T12:00:00Z", "baseRefName": "main"})

        def _proc(stdout: str, rc: int = 0):
            return subprocess.CompletedProcess(args=["gh"], returncode=rc, stdout=stdout, stderr="")

        with isolated_hermes_home(stores=True):
            with mock.patch("factonio.repos._run_gh", return_value=_proc(red_payload)):
                gate = inspect_pr_gate("acme/sample", 12)
                self.assertTrue(gate["ok"])
                self.assertFalse(gate["ready_to_merge"])
                self.assertTrue(any("Failed checks" in b for b in gate["blockers"]))

            with mock.patch("factonio.repos._run_gh", return_value=_proc(green_payload)):
                stale = merge_pr("acme/sample", 12, expected_head_sha="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb")
                self.assertFalse(stale["merged"])
                self.assertIn("HEAD mismatch", stale["error"])

            with mock.patch(
                "factonio.repos._run_gh",
                side_effect=[_proc(green_payload), _proc(""), _proc(merged_readback)],
            ):
                merged = merge_pr("acme/sample", 12, expected_head_sha="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
                self.assertTrue(merged["ok"])
                self.assertTrue(merged["merged"])
                self.assertFalse(merged["queued"])


class TestAcceptanceIsolation(unittest.TestCase):
    """`acceptance.md` replaces `spec.md` on Black-Box cards only; `spec.md` stays for implement / diff."""

    _BB_ACCEPTANCE_NOTE = "(public Goals, Acceptance Criteria, Non-goals & Verification commands only)"
    _BB_SPEC_NOTE = "(read ONLY the Goals & Acceptance Criteria sections)"

    def _bodies(self, ver: dict) -> tuple[list[str], list[str]]:
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing

        lanes = (ver.get("panel") or {}).get("lanes") or [ver]
        with connect_closing() as conn:
            diffs = [kb.get_task(conn, lane["verify_code_task_id"]).body or "" for lane in lanes]
            bbs = [kb.get_task(conn, lane["verify_behavior_task_id"]).body or "" for lane in lanes]
        return diffs, bbs

    def _repo(self, home: Path) -> Path:
        from factonio.repos import add_repo

        repo = home / "dev" / "acc"
        repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        add_repo("acme/acc", local_path=str(repo), clone=False, inspect_remote=False)
        return repo

    def test_definition_cards_name_acceptance_output_except_investigate_and_direct(self):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing
        from factonio.orchestrator import acceptance_file_path, start_workstream

        with isolated_hermes_home(stores=True) as home:
            self._repo(home)
            for kind in ("feature", "bug", "refactor", "perf"):
                with self.subTest(kind=kind):
                    res = start_workstream("acme/acc", f"Work {kind}", mode=kind, session_id="s")
                    self.assertEqual(res["acceptance_path"], str(acceptance_file_path(res["workstream"])))
                    with connect_closing() as conn:
                        body = kb.get_task(conn, res["task_id"]).body or ""
                    self.assertIn(f"- Acceptance Contract output path: `{res['acceptance_path']}`", body)
                    self.assertIn("ONLY the Goals & Acceptance Criteria, the Non-goals", body)
                    self.assertIn("zero Technical approach", body)
                    self.assertFalse(Path(res["acceptance_path"]).exists())
            for kwargs in ({"mode": "investigate"}, {"mode": "quick"}, {"mode": "bug", "skip_define": True}):
                with self.subTest(**kwargs):
                    res = start_workstream("acme/acc", f"Other {kwargs}", session_id="s", **kwargs)
                    self.assertIsNone(res["acceptance_path"])
                    with connect_closing() as conn:
                        self.assertNotIn("acceptance.md", kb.get_task(conn, res["task_id"]).body or "")

    def test_blackbox_reads_acceptance_md_for_pr_local_and_panel_targets(self):
        from factonio.orchestrator import acceptance_file_path, spawn_verification_pair, spec_file_path
        from factonio.trail import query_decisions

        with isolated_hermes_home(stores=True) as home:
            repo = self._repo(home)
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-q",
                            "--allow-empty", "-m", "init"], check=True)
            subprocess.run(["git", "-C", str(repo), "branch", "feat/x"], check=True)
            sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True,
                                 check=True).stdout.strip()
            workstream = "acme-acc-i3"
            acceptance = acceptance_file_path(workstream)
            acceptance.write_text("## Goals and acceptance criteria\n- works\n", encoding="utf-8")
            panel = ["openai/gpt-5", "anthropic/claude-sonnet-4"]
            targets = {
                "pr": {"pr_number": 5},
                "local": {"branch": "feat/x", "head_sha": sha},
                "panel": {"pr_number": 6, "rigor": "high", "panel_models": panel},
                "panel-local": {"branch": "feat/x", "head_sha": sha, "rigor": "high", "panel_models": panel},
            }
            for label, kwargs in targets.items():
                with self.subTest(target=label):
                    ver = spawn_verification_pair("acme/acc", workstream, session_id="s", **kwargs)
                    self.assertEqual(ver["acceptance_path"], str(acceptance))
                    ev = [r for r in query_decisions(workstream=workstream) if r["decision"] == "spawn_verify"][0]["evidence"]
                    self.assertEqual((ev.get("acceptance_contract"), "acceptance_path" in ev), (True, False))
                    diffs, bbs = self._bodies(ver)
                    self.assertGreaterEqual(len(bbs), 1 if "panel" not in label else 2)
                    for bb in bbs:
                        self.assertIn(f"- Acceptance Contract: `{acceptance}` {self._BB_ACCEPTANCE_NOTE}", bb)
                        self.assertNotIn("spec.md", bb)
                    for diff in diffs:
                        self.assertIn(str(spec_file_path(workstream)), diff)
                        self.assertNotIn("acceptance.md", diff)

    def test_blackbox_falls_back_to_spec_md_byte_identically(self):
        from factonio.orchestrator import acceptance_file_path, spawn_verification_pair, spec_file_path
        from factonio.trail import query_decisions

        with isolated_hermes_home(stores=True) as home:
            self._repo(home)
            workstream = "acme-acc-i4"
            path = acceptance_file_path(workstream)
            real = home / "real-acceptance.md"
            real.write_text("## Goals\n- real\n", encoding="utf-8")
            baseline = spawn_verification_pair("acme/acc", workstream, pr_number=1, session_id="s")
            self.assertNotIn("acceptance_path", baseline)
            ev = [r for r in query_decisions(workstream=workstream) if r["decision"] == "spawn_verify"][0]["evidence"]
            self.assertNotIn("acceptance_contract", ev)
            base_bb = self._bodies(baseline)[1][0]
            cases = {
                "empty": lambda: path.write_text("", encoding="utf-8"),
                "whitespace": lambda: path.write_text(" \n\t\n", encoding="utf-8"),
                "non-utf8": lambda: path.write_bytes(b"\xff\xfe\x00bad"),
                "symlink": lambda: path.symlink_to(real),
                "directory": lambda: path.mkdir(),
            }
            for label, make in cases.items():
                with self.subTest(case=label):
                    make()
                    try:
                        ver = spawn_verification_pair("acme/acc", workstream, pr_number=1, session_id="s")
                        self.assertNotIn("acceptance_path", ver)
                        self.assertEqual(set(ver), set(baseline))
                        bb = self._bodies(ver)[1][0]
                        self.assertIn(f"- Acceptance Contract: `{spec_file_path(workstream)}` {self._BB_SPEC_NOTE}", bb)
                        self.assertNotIn("acceptance.md", bb)
                        self.assertEqual(bb, base_bb)
                    finally:
                        if path.is_dir() and not path.is_symlink():
                            path.rmdir()
                        else:
                            path.unlink(missing_ok=True)
            if hasattr(os, "geteuid") and os.geteuid() != 0:
                path.write_text("## Goals\n", encoding="utf-8")
                path.chmod(0)
                try:
                    ver = spawn_verification_pair("acme/acc", workstream, pr_number=1, session_id="s")
                    self.assertNotIn("acceptance_path", ver)
                finally:
                    path.chmod(0o600)

    def test_acceptance_in_symlinked_run_dir_or_malformed_path_falls_back(self):
        from factonio.orchestrator import _has_acceptance_file, acceptance_file_path, run_data_dir

        with isolated_hermes_home(stores=True) as home:
            workstream = "acme-acc-i6"
            self.assertIsNone(_has_acceptance_file(workstream))
            run_dir = run_data_dir(workstream)
            real = home / "elsewhere"
            real.mkdir()
            (real / "acceptance.md").write_text("## Goals\n- leaked\n", encoding="utf-8")
            run_dir.rmdir()
            run_dir.symlink_to(real, target_is_directory=True)
            self.assertTrue(acceptance_file_path(workstream).is_file())
            self.assertIsNone(_has_acceptance_file(workstream))
            for bad in (Path("/tmp/acc\x00eptance.md"), Path("/tmp/\ud800/acceptance.md")):
                with self.subTest(path=ascii(str(bad))), \
                        mock.patch("factonio.orchestrator.acceptance_file_path", return_value=bad):
                    self.assertIsNone(_has_acceptance_file(workstream))

    def test_implementation_cards_keep_spec_md_when_acceptance_exists(self):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing
        from factonio.orchestrator import acceptance_file_path, spawn_build_card, spec_file_path

        with isolated_hermes_home(stores=True) as home:
            self._repo(home)
            workstream = "acme-acc-i5"
            acceptance_file_path(workstream).write_text("## Goals\n- x\n", encoding="utf-8")
            impl = spawn_build_card("acme/acc", workstream, "Unit", "Body", session_id="s")
            with connect_closing() as conn:
                body = kb.get_task(conn, impl["task_id"]).body or ""
            self.assertIn(f"- Specification: `{spec_file_path(workstream)}`", body)
            self.assertNotIn("acceptance.md", body)


_CONFIG_REPO_YAML = """plugins:
  entries:
    factonio:
      settings:
        design_provider: hermes
        design_approval: ask
        repos:
          acme-legacy:
            slug: acme-legacy
            repo: acme/legacy
            url: https://github.com/acme/legacy
            path: /tmp/acme-legacy
            project_slug: acme-legacy
            default_branch: trunk
            merge_policy: ask
            max_fix_rounds: 2
            has_required_checks: true
            required_checks: [ci, lint]
            ci_contract: strict
            design_provider: "off"
            design_approval: auto
            models:
              implement: {provider: anthropic, model: claude-x}
"""


class TestRepoUpdate(unittest.TestCase):
    def _register(self, home: Path, spec: str = "acme/sample", **kw):
        from factonio.repos import add_repo

        local = home / "dev" / spec.split("/")[1]
        local.mkdir(parents=True, exist_ok=True)
        (local / ".git").mkdir(exist_ok=True)
        return add_repo(spec, local_path=str(local), clone=False, inspect_remote=False, **kw)

    def _store(self, home: Path) -> dict:
        return json.loads((home / "plugin-data" / "factonio" / "repos.json").read_text(encoding="utf-8"))

    def test_merge_policies_constant(self):
        from factonio.config.config import MERGE_POLICIES

        self.assertEqual(MERGE_POLICIES, ("auto", "ask"))

    def test_update_repo_updates_only_supplied_fields(self):
        from factonio.config.config import get_repo
        from factonio.repos import update_repo

        with isolated_hermes_home(stores=True) as home:
            self._register(home)
            res = update_repo("acme/sample", merge_policy=" ASK ", max_retries=5)
            self.assertTrue(res["ok"])
            self.assertEqual(res["updated_fields"], ["max_retries", "merge_policy"])
            self.assertEqual(res["repo"]["merge_policy"], "ask")
            self.assertEqual(res["repo"]["max_retries"], 5)
            stored = self._store(home)["acme-sample"]
            self.assertEqual(stored["merge_policy"], "ask")
            self.assertEqual(stored["max_retries"], 5)
            self.assertEqual(stored["default_branch"], "main")

            res2 = update_repo("acme-sample", default_branch="develop", design_provider="Hermes", design_approval="auto")
            self.assertEqual(res2["repo"]["default_branch"], "develop")
            repo = get_repo("acme-sample")
            assert repo is not None
            self.assertEqual(repo["design_provider"], "hermes")
            self.assertEqual(repo["design_approval"], "auto")
            self.assertEqual(repo["merge_policy"], "ask")

    def test_update_repo_validation_is_strict_and_atomic(self):
        from factonio.repos import RepoNotFoundError, update_repo

        with isolated_hermes_home(stores=True) as home:
            self._register(home)
            before = self._store(home)

            with self.assertRaises(RepoNotFoundError):
                update_repo("nope/missing", merge_policy="ask")
            self.assertTrue(issubclass(RepoNotFoundError, LookupError))
            with self.assertRaises(ValueError):
                update_repo("acme/sample")

            bad_cases = [
                {"merge_policy": None},
                {"merge_policy": ""},
                {"merge_policy": "always"},
                {"max_retries": True},
                {"max_retries": 2.0},
                {"max_retries": None},
                {"max_retries": "3"},
                {"max_retries": 0},
                {"max_retries": -1},
                {"default_branch": None},
                {"default_branch": "   "},
                {"default_branch": "-main"},
                {"default_branch": "a..b"},
                {"default_branch": "my branch"},
                {"default_branch": "ma\x01in"},
                {"design_provider": "claude"},
                {"design_provider": 3},
                {"design_approval": "never"},
                # Valid field + invalid field: nothing must be written.
                {"merge_policy": "ask", "max_retries": 0},
            ]
            for kwargs in bad_cases:
                with self.subTest(kwargs=kwargs):
                    with self.assertRaises(ValueError):
                        update_repo("acme/sample", **kwargs)
            self.assertEqual(self._store(home), before)

    def test_clearing_design_overrides_inherits_global_defaults(self):
        from factonio.config.config import resolve_design_provider, save_settings
        from factonio.repos import update_repo

        with isolated_hermes_home(stores=True) as home:
            self._register(home)
            save_settings({"design_provider": "off", "design_approval": "auto"})
            update_repo("acme/sample", design_provider="hermes", design_approval="ask")
            d = resolve_design_provider(repo_slug="acme-sample")
            self.assertEqual((d["configured"], d["approval"]), ("hermes", "ask"))

            for token in (None, "", "inherit", "DEFAULT"):
                with self.subTest(token=token):
                    update_repo("acme/sample", design_provider="hermes", design_approval="ask")
                    update_repo("acme/sample", design_provider=token, design_approval=token)
                    stored = self._store(home)["acme-sample"]
                    self.assertNotIn("design_provider", stored)
                    self.assertNotIn("design_approval", stored)
                    d = resolve_design_provider(repo_slug="acme-sample")
                    self.assertEqual((d["configured"], d["approval"]), ("off", "auto"))

    def test_update_config_yaml_only_repo_migrates_all_fields(self):
        from factonio.config.config import get_repo, list_repos, resolve_design_provider, resolve_phase_model
        from factonio.repos import update_repo

        with isolated_hermes_home(stores=True) as home:
            (home / "config.yaml").write_text(_CONFIG_REPO_YAML, encoding="utf-8")
            self.assertFalse((home / "plugin-data" / "factonio" / "repos.json").exists())
            original = list_repos()["acme-legacy"]

            res = update_repo("acme/legacy", max_retries=7, design_provider="inherit")
            self.assertEqual(res["updated_fields"], ["design_provider", "max_retries"])
            stored = self._store(home)["acme-legacy"]
            expected = {k: v for k, v in original.items() if k not in ("design_provider", "max_fix_rounds")}
            expected["max_retries"] = 7
            self.assertEqual(stored, expected)
            self.assertEqual(stored["required_checks"], ["ci", "lint"])
            self.assertEqual(stored["models"], {"implement": {"provider": "anthropic", "model": "claude-x"}})

            repo = get_repo("acme-legacy")
            assert repo is not None
            self.assertNotIn("design_provider", repo)
            d = resolve_design_provider(repo_slug="acme-legacy")
            self.assertEqual(d["configured"], "hermes")
            self.assertEqual(d["approval"], "auto")
            self.assertEqual(resolve_phase_model("implement", repo_slug="acme-legacy")["model"], "claude-x")
            # config.yaml itself is untouched.
            self.assertEqual((home / "config.yaml").read_text(encoding="utf-8"), _CONFIG_REPO_YAML)

    def test_list_repos_returns_deep_copies(self):
        from factonio.config.config import list_repos

        with isolated_hermes_home(stores=True) as home:
            (home / "config.yaml").write_text(_CONFIG_REPO_YAML, encoding="utf-8")
            first = list_repos()
            first["acme-legacy"]["required_checks"].append("mutated")
            first["acme-legacy"]["models"]["implement"]["model"] = "mutated"
            second = list_repos()
            self.assertEqual(second["acme-legacy"]["required_checks"], ["ci", "lint"])
            self.assertEqual(second["acme-legacy"]["models"]["implement"]["model"], "claude-x")

    def test_add_repo_rerun_preserves_overrides(self):
        from factonio.config.config import list_repos, save_settings
        from factonio.repos import update_repo

        with isolated_hermes_home(stores=True) as home:
            self._register(home)
            update_repo(
                "acme/sample",
                merge_policy="ask",
                max_retries=6,
                default_branch="develop",
                design_provider="off",
                design_approval="auto",
            )
            repos = list_repos()
            repos["acme-sample"]["ci_contract"] = "strict"
            repos["acme-sample"]["models"] = {"verify": "other-model"}
            save_settings({"repos": repos})

            res = self._register(home)
            r = res["repo"]
            self.assertEqual(r["merge_policy"], "ask")
            self.assertEqual(r["max_retries"], 6)
            self.assertEqual(r["default_branch"], "develop")
            self.assertEqual(r["design_provider"], "off")
            self.assertEqual(r["design_approval"], "auto")
            self.assertEqual(r["ci_contract"], "strict")
            self.assertEqual(r["models"], {"verify": "other-model"})

            res = self._register(
                home,
                merge_policy="auto",
                max_retries=2,
                default_branch="release",
                design_provider="inherit",
                design_approval="ask",
            )
            r = res["repo"]
            self.assertEqual((r["merge_policy"], r["max_retries"], r["default_branch"]), ("auto", 2, "release"))
            self.assertNotIn("design_provider", r)
            self.assertEqual(r["design_approval"], "ask")

    def test_add_repo_uses_shared_validators(self):
        with isolated_hermes_home(stores=True) as home:
            for kwargs in (
                {"merge_policy": "always"},
                {"max_retries": 0},
                {"max_retries": True},
                {"default_branch": "bad branch"},
                {"design_provider": "nope"},
                {"design_approval": "never"},
            ):
                with self.subTest(kwargs=kwargs):
                    with self.assertRaises(ValueError):
                        self._register(home, **kwargs)
            self.assertFalse((home / "plugin-data" / "factonio" / "repos.json").exists())

            r = self._register(home, default_branch="develop", design_provider="hermes")["repo"]
            self.assertEqual(r["default_branch"], "develop")
            self.assertEqual(r["design_provider"], "hermes")
            self.assertNotIn("design_approval", r)
            self.assertEqual(r["merge_policy"], "ask")
            self.assertEqual(r["max_retries"], 3)


def _mp_update_worker(barrier, kwargs, queue):
    """Child-process entry: wait on the barrier, then call update_repo concurrently."""
    try:
        from factonio.repos import update_repo

        barrier.wait(timeout=30)
        res = update_repo("acme/sample", **kwargs)
        queue.put(("ok", bool(res.get("ok"))))
    except BaseException as exc:  # noqa: BLE001 - report every failure to the parent
        queue.put(("error", f"{type(exc).__name__}: {exc}"))


class TestRepoStoreConcurrency(unittest.TestCase):
    def _register(self, home: Path, spec: str):
        from factonio.repos import add_repo

        local = home / "dev" / spec.split("/")[1]
        local.mkdir(parents=True, exist_ok=True)
        (local / ".git").mkdir(exist_ok=True)
        return add_repo(spec, local_path=str(local), clone=False, inspect_remote=False)

    def _store_path(self, home: Path) -> Path:
        return home / "plugin-data" / "factonio" / "repos.json"

    def test_concurrent_thread_updates_preserve_all_changes(self):
        import threading

        from factonio.config import config as cfg
        from factonio.repos import update_repo

        with isolated_hermes_home(stores=True) as home:
            self._register(home, "acme/sample")
            self._register(home, "acme/other")

            # Widen the race window: every read of the store yields to other threads.
            real_read = cfg._read_repos_store

            def slow_read():
                data = real_read()
                time.sleep(0.02)
                return data

            jobs = [
                ("acme/sample", {"merge_policy": "auto"}),
                ("acme/sample", {"max_retries": 7}),
                ("acme/other", {"default_branch": "develop"}),
                ("acme/other", {"design_provider": "hermes"}),
            ]
            barrier = threading.Barrier(len(jobs))
            results: list = [None] * len(jobs)

            def run(i, repo, kwargs):
                barrier.wait(timeout=10)
                try:
                    results[i] = update_repo(repo, **kwargs)
                except BaseException as exc:  # noqa: BLE001
                    results[i] = exc

            with mock.patch.object(cfg, "_read_repos_store", slow_read):
                threads = [threading.Thread(target=run, args=(i, r, k)) for i, (r, k) in enumerate(jobs)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=30)

            for res in results:
                self.assertIsInstance(res, dict, msg=repr(res))
                self.assertTrue(res["ok"])
            store = json.loads(self._store_path(home).read_text(encoding="utf-8"))
            self.assertEqual(store["acme-sample"]["merge_policy"], "auto")
            self.assertEqual(store["acme-sample"]["max_retries"], 7)
            self.assertEqual(store["acme-other"]["default_branch"], "develop")
            self.assertEqual(store["acme-other"]["design_provider"], "hermes")
            self.assertEqual(store["acme-other"]["merge_policy"], "ask")
            self.assertEqual(store["acme-other"]["max_retries"], 3)
            leftovers = [p.name for p in self._store_path(home).parent.glob("*.tmp")]
            self.assertEqual(leftovers, [])

    def test_concurrent_process_updates_never_corrupt_store(self):
        import multiprocessing

        from factonio.config.config import get_repo

        try:
            ctx = multiprocessing.get_context("fork")
        except ValueError:
            self.skipTest("fork start method unavailable on this platform")

        trials = 8
        for trial in range(trials):
            with self.subTest(trial=trial), isolated_hermes_home(stores=True) as home:
                self._register(home, "acme/sample")
                barrier = ctx.Barrier(2)
                queue = ctx.Queue()
                procs = [
                    ctx.Process(target=_mp_update_worker, args=(barrier, {"merge_policy": "auto"}, queue)),
                    ctx.Process(target=_mp_update_worker, args=(barrier, {"max_retries": 9}, queue)),
                ]
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", DeprecationWarning)
                    for p in procs:
                        p.start()
                outcomes = [queue.get(timeout=60) for _ in procs]
                for p in procs:
                    p.join(timeout=60)
                    self.assertEqual(p.exitcode, 0)
                self.assertEqual(outcomes, [("ok", True), ("ok", True)], msg=repr(outcomes))

                raw = self._store_path(home).read_text(encoding="utf-8")
                store = json.loads(raw)  # must be well-formed JSON
                self.assertEqual(store["acme-sample"]["merge_policy"], "auto")
                self.assertEqual(store["acme-sample"]["max_retries"], 9)
                repo = get_repo("acme/sample")
                self.assertIsNotNone(repo)
                leftovers = [p.name for p in self._store_path(home).parent.glob("*.tmp")]
                self.assertEqual(leftovers, [])

    def test_save_repos_store_uses_unique_temp_and_cleans_up_on_failure(self):
        from factonio.config import config as cfg

        with isolated_hermes_home(stores=True) as home:
            self._register(home, "acme/sample")
            before = self._store_path(home).read_text(encoding="utf-8")
            with mock.patch.object(cfg.os, "replace", side_effect=OSError("boom")):
                with self.assertRaises(OSError):
                    cfg.save_repos_store({"x": {"repo": "a/b"}})
            self.assertEqual(self._store_path(home).read_text(encoding="utf-8"), before)
            self.assertEqual(list(self._store_path(home).parent.glob("*.tmp")), [])
            self.assertFalse((self._store_path(home).parent / "repos.json.tmp").exists())


class TestDesignProviderResolution(unittest.TestCase):
    """Pure-Hermes default, legacy `auto` alias, and `claude` probing only on explicit opt-in."""

    def _vendor_creds(self, home: Path) -> None:
        creds = home / ".claude" / ".credentials.json"
        creds.parent.mkdir(parents=True, exist_ok=True)
        creds.write_text("{}", encoding="utf-8")

    def test_detect_ignores_credential_store_and_oauth_env(self):
        from factonio.config.config import detect_claude_design_support

        with isolated_hermes_home(stores=True) as home:
            self._vendor_creds(home)
            env = {"HOME": str(home), "CLAUDE_CODE_OAUTH_TOKEN": "tok"}
            with mock.patch.dict(os.environ, env), mock.patch("shutil.which", return_value=None):
                self.assertEqual(detect_claude_design_support(), {"claude_bin": None, "available": False})
            with mock.patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": ""}), \
                    mock.patch("shutil.which", return_value="/opt/bin/claude"):
                self.assertEqual(detect_claude_design_support(), {"claude_bin": "/opt/bin/claude", "available": True})

    def test_default_and_legacy_auto_resolve_to_hermes_without_probing(self):
        from factonio.config.config import resolve_design_provider, save_settings

        with isolated_hermes_home(stores=True) as home:
            self._vendor_creds(home)
            with mock.patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "tok"}), \
                    mock.patch("shutil.which", return_value="/opt/bin/claude") as which:
                d = resolve_design_provider()
                self.assertEqual((d["configured"], d["effective"]), ("hermes", "hermes"))
                save_settings({"design_provider": "auto"})
                legacy = resolve_design_provider()
                override = resolve_design_provider(override="AUTO")
            which.assert_not_called()
            for res in (legacy, override):
                self.assertEqual((res["configured"], res["effective"]), ("auto", "hermes"))
                self.assertEqual((res["claude_available"], res["claude_bin"]), (False, None))
                self.assertNotIn("credentials", res["reason"])

    def test_legacy_auto_in_repos_json_resolves_and_stays_editable(self):
        from factonio.config.config import resolve_design_provider
        from factonio.repos import add_repo, update_repo

        with isolated_hermes_home(stores=True) as home:
            local = home / "dev" / "sample"
            (local / ".git").mkdir(parents=True)
            add_repo("acme/sample", local_path=str(local), clone=False, inspect_remote=False)
            store = home / "plugin-data" / "factonio" / "repos.json"
            data = json.loads(store.read_text(encoding="utf-8"))
            data["acme-sample"]["design_provider"] = "auto"
            store.write_text(json.dumps(data), encoding="utf-8")
            with mock.patch("factonio.config.config.detect_claude_design_support") as probe:
                d = resolve_design_provider(repo_slug="acme-sample")
                update_repo("acme/sample", max_retries=4)
            probe.assert_not_called()
            self.assertEqual((d["configured"], d["effective"]), ("auto", "hermes"))
            with self.assertRaises(ValueError):
                update_repo("acme/sample", design_provider="auto")

    def test_claude_design_probes_only_the_cli(self):
        from factonio.config.config import resolve_design_provider

        with isolated_hermes_home(stores=True):
            for configured in ("hermes", "off"):
                with mock.patch("factonio.config.config.detect_claude_design_support") as probe:
                    resolve_design_provider(override=configured)
                probe.assert_not_called()
            with mock.patch("shutil.which", return_value=None):
                missing = resolve_design_provider(override="claude-design")
            self.assertEqual((missing["effective"], missing["claude_available"]), ("claude-design", False))
            self.assertIn("`claude` CLI on PATH", missing["reason"])
            self.assertNotIn(".credentials.json", missing["reason"])
            with mock.patch("shutil.which", return_value="/opt/bin/claude"):
                found = resolve_design_provider(override="claude-design")
            self.assertEqual((found["claude_available"], found["claude_bin"]), (True, "/opt/bin/claude"))
            with self.assertRaises(ValueError):
                resolve_design_provider(override="claude")


MISE_RUNTIME = {"runner": "mise", "config_file": "mise.toml", "tools": ["node@20", "python@3.12"]}
DEVCONTAINER_RUNTIME = {"runner": "devcontainer", "config_path": ".devcontainer/ci.json", "workspace_folder": "/workspaces/app"}


def _write_harness(root: Path, manifest: dict) -> Path:
    hdir = root / ".factonio"
    hdir.mkdir(parents=True, exist_ok=True)
    (hdir / "verify.md").write_text("# Verify\n", encoding="utf-8")
    (hdir / "harness.json").write_text(json.dumps(manifest), encoding="utf-8")
    return root


class TestCardRuntimeWrapperInstructions(unittest.TestCase):
    """Build and Behavior Check Cards carry runner wrapper lines only for a v3 non-`host` runtime."""

    def test_host_v2_absent_and_invalid_runtimes_render_nothing(self):
        from factonio.orchestrator.contracts import contract_runtime_lines

        for manifest in (None, [], {}, {"schema_version": 3}, {"schema_version": 3, "runtime": {"runner": "host"}},
                         {"schema_version": 2, "runtime": MISE_RUNTIME}, {"schema_version": True, "runtime": MISE_RUNTIME},
                         {"schema_version": 3.0, "runtime": MISE_RUNTIME}, {"schema_version": "3", "runtime": MISE_RUNTIME},
                         {"schema_version": 3, "runtime": {"runner": "docker"}}, {"schema_version": 3, "runtime": None},
                         {"schema_version": 3, "runtime": {"runner": "mise", "tools": "node@20"}},
                         {"schema_version": 3, "runtime": {"runner": "devcontainer", "initializeCommand": "x"}}):
            for strict in (True, False):
                with self.subTest(manifest=manifest, strict=strict):
                    self.assertEqual(contract_runtime_lines(manifest, strict_barrier=strict), [])

    def test_mise_and_devcontainer_render_runner_options_and_host_boundary(self):
        from factonio.orchestrator.contracts import contract_runtime_lines

        mise = contract_runtime_lines({"schema_version": 3, "runtime": MISE_RUNTIME})
        self.assertTrue(mise[0].startswith("- Runtime: `mise` (`config_file`: `mise.toml`; `tools`: `node@20 python@3.12`): "
                                           "`hermes factonio harness` runs setup steps"))
        self.assertIn("`MISE_CONFIG_FILE=mise.toml mise exec node@20 python@3.12 -- <command>`", mise[1])
        self.assertIn("`mise exec -- <command>`", contract_runtime_lines({"schema_version": 3, "runtime": {"runner": "mise"}})[1])
        dev = contract_runtime_lines({"schema_version": 3, "runtime": DEVCONTAINER_RUNTIME}, strict_barrier=False)
        self.assertIn("(`config_path`: `.devcontainer/ci.json`; `workspace_folder`: `/workspaces/app`)", dev[0])
        self.assertIn("from `.devcontainer/ci.json` mounted at `/workspaces/app`", dev[1])
        self.assertIn("host-side `initializeCommand` is refused", dev[1])
        bare = contract_runtime_lines({"schema_version": 3, "runtime": {"runner": "devcontainer"}})
        self.assertTrue(bare[0].startswith("- Runtime: `devcontainer`: "))
        self.assertIn("from `.devcontainer/devcontainer.json`. A config", bare[1])
        for lines in (mise, dev, bare):
            self.assertEqual(len(lines), 3)
            self.assertIn("Git probes, gate-loosening, owner approval and scenario isolation checks stay on the host", lines[2])
            self.assertTrue(all(line.startswith("- ") and "\n" not in line for line in lines))

    def test_option_tokens_fail_closed_and_only_strict_mode_drops_barrier_references(self):
        from factonio.orchestrator import contracts

        manifest = {"schema_version": 3, "runtime": {"runner": "mise"}}
        cases = {"barrier": ({"runner": "mise", "config_file": "x/holdout/m.toml"}, True),
                 "barrier tool": ({"runner": "mise", "tools": ["node@20", "holdout@1"]}, True),
                 "backtick": ({"runner": "mise", "config_file": "a`b"}, False),
                 "control": ({"runner": "devcontainer", "workspace_folder": "/w\u202e"}, False),
                 "partial tools": ({"runner": "mise", "tools": ["node@20", ""]}, False)}
        for name, (canonical, inline_ok) in cases.items():
            with self.subTest(name), mock.patch.object(contracts, "validate_runtime",
                                                                side_effect=lambda _raw, c=canonical: dict(c)):
                self.assertEqual(contracts.contract_runtime_lines(manifest), [])
                relaxed = contracts.contract_runtime_lines(manifest, strict_barrier=False)
                self.assertEqual(bool(relaxed), inline_ok)
        with mock.patch.object(contracts, "validate_runtime", side_effect=RuntimeError("no runner registered")):
            self.assertEqual(contracts.contract_runtime_lines(manifest), [])

    def test_build_and_behavior_cards_render_runtime_only_for_non_host_runners(self):
        from factonio.orchestrator import _format_harness_section, _format_impl_verification_contract

        hooks = [{"name": "unit", "kind": "static_check", "command": "true"}]
        with isolated_hermes_home(stores=True) as home:
            sections = {}
            for name, runtime in (("absent", None), ("host", {"runner": "host"}), ("mise", MISE_RUNTIME),
                                  ("devcontainer", DEVCONTAINER_RUNTIME)):
                manifest = {"schema_version": 3, "hooks": hooks, **({"runtime": runtime} if runtime else {})}
                repo = _write_harness(home / name, manifest)
                sections[name] = (_format_impl_verification_contract(repo), _format_harness_section(repo))
            for impl, bb in sections.values():
                self.assertIn("## Repo Verification Contract", impl)
                self.assertIn("## Repo Verification Harness", bb)
            for card in (0, 1):
                self.assertNotIn("Runtime", sections["absent"][card])
                self.assertEqual(sections["host"][card], sections["absent"][card].replace(str(home / "absent"), str(home / "host")))
                self.assertIn("- Runtime: `mise` (`config_file`: `mise.toml`", sections["mise"][card])
                self.assertIn("host-side `initializeCommand` is refused", sections["devcontainer"][card])
                self.assertNotIn("holdout", sections["mise"][card])
            impl = sections["mise"][0]
            self.assertLess(impl.index("- Runtime:"), impl.index("Before opening or updating the PR"))

    def test_build_cards_carry_the_setup_line_only_when_setup_steps_are_declared(self):
        from factonio.orchestrator import _format_harness_section, _format_impl_verification_contract
        from factonio.orchestrator.contracts import SETUP_CONTRACT_LINE, contract_setup_lines

        self.assertIn("`hermes factonio harness setup .` from the Worktree root", SETUP_CONTRACT_LINE)
        self.assertIn('`eval "$(hermes factonio harness env .)"` before ad hoc installs', SETUP_CONTRACT_LINE)
        for manifest in (None, [], {}, {"setup_steps": []}, {"setup_steps": "x"}, {"setup_command": ["make"]}):
            with self.subTest(manifest=manifest):
                self.assertEqual(contract_setup_lines(manifest), [])
        hooks = [{"name": "unit", "kind": "static_check", "command": "true"}]
        with isolated_hermes_home(stores=True) as home:
            steps = [{"cwd": ".", "argv": ["npm", "ci"]}]
            repo = _write_harness(home / "s", {"schema_version": 3, "hooks": hooks, "setup_steps": steps})
            impl = _format_impl_verification_contract(repo)
            self.assertEqual(impl.count(SETUP_CONTRACT_LINE), 1)
            self.assertLess(impl.index(SETUP_CONTRACT_LINE), impl.index("Before opening or updating the PR"))
            self.assertNotIn("harness setup", _format_harness_section(repo))
            bare = _write_harness(home / "b", {"schema_version": 3, "hooks": hooks})
            self.assertNotIn("- Setup:", _format_impl_verification_contract(bare))


if __name__ == "__main__":
    unittest.main()
