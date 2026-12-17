"""Unit tests for the Foundation-layer modules and the extracted `verification` projections."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

SHA40 = "a" * 40
SHA64 = "b" * 64


class TestVocabulary(unittest.TestCase):
    def test_trail_phases_are_the_13_recordable_phases(self):
        from factonio.foundation.vocabulary import TRAIL_PHASES

        self.assertEqual(
            TRAIL_PHASES,
            ("define", "design", "build", "verify", "publish", "gate", "merge", "intake", "harness", "eval",
             "escape", "watchdog", "retro"),
        )
        self.assertEqual(len(set(TRAIL_PHASES)), 13)

    def test_legacy_modules_re_export_the_same_objects(self):
        from factonio.arena import arena
        from factonio.config import config
        from factonio.evals import eval_skills
        from factonio import harness, repos, trail
        from factonio.repos import issues
        from factonio.foundation import vocabulary

        pairs = [
            (config.WORKSTREAM_MODES, vocabulary.WORKSTREAM_MODES),
            (config.PUBLISH_POLICIES, vocabulary.PUBLISH_POLICIES),
            (config.MERGE_METHODS, vocabulary.MERGE_METHODS),
            (config._VENDOR_ALIASES, vocabulary.VENDOR_ALIASES),
            (config._ROUTER_PROVIDERS, vocabulary.ROUTER_PROVIDERS),
            (eval_skills._VENDOR_ALIASES, vocabulary.VENDOR_ALIASES),
            (harness.HOOK_KINDS, vocabulary.HOOK_KINDS),
            (arena.ARENA_TARGETS, vocabulary.ARENA_TARGETS),
            (issues.FIX_VERDICTS, vocabulary.FIX_VERDICTS),
            (issues.TRIAGE_ACTIONS, vocabulary.TRIAGE_ACTIONS),
            (repos.WORKTREE_BUCKETS, vocabulary.WORKTREE_BUCKETS),
            (trail.TRAIL_SIGNALS, vocabulary.TRAIL_SIGNALS),
            (trail.AUDIT_FINDING_KINDS, vocabulary.AUDIT_FINDING_KINDS),
            (trail.RECALL_CATEGORIES, vocabulary.RECALL_CATEGORIES),
            (trail._GATE_LOOSENING_TOKENS, vocabulary.GATE_LOOSENING_TOKENS),
            (trail.scrub_public, vocabulary.scrub_public),
            (trail.contains_holdout_reference, vocabulary.contains_holdout_reference),
            (trail._parse_iso, vocabulary.parse_iso),
        ]
        for legacy, canonical in pairs:
            self.assertIs(legacy, canonical)

    def test_parse_iso_returns_aware_utc_and_rejects_unrepresentable(self):
        from datetime import datetime, timezone

        from factonio.foundation.vocabulary import parse_iso

        expected = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        for text in ("2026-01-02T03:04:05Z", " 2026-01-02T03:04:05z ", "2026-01-02T03:04:05", "2026-01-02T04:04:05+01:00"):
            with self.subTest(text=text):
                parsed = parse_iso(text)
                self.assertEqual(parsed, expected)
                self.assertIs(parsed.tzinfo, timezone.utc)
        for text in ("", "not-a-date", "0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_iso(text)

    def test_holdout_detection_and_public_scrub(self):
        from factonio.foundation.vocabulary import contains_holdout_reference, redact_holdout_text, scrub_public

        for text in ("runs/x/holdout/case.md", "HOLD-OUT", "ho\x1b[31mldout/a", "h\u200bold\u200bout", "hol\tdout/x"):
            self.assertTrue(contains_holdout_reference(text), repr(text))
        for text in ("hold out for review", "", None, "household"):
            self.assertFalse(contains_holdout_reference(text), repr(text))
        self.assertEqual(redact_holdout_text("see holdout/a b.md now"), "[redacted]")
        self.assertEqual(
            scrub_public({"holdout_path": "x", "why": "read holdout/a", "n": float("inf"), "ok": ["plain"]}),
            {"why": "[redacted]", "n": None, "ok": ["plain"]},
        )

    def test_gate_loosening_hint_scrub(self):
        from factonio.foundation.vocabulary import norm_token_text, scrub_loosening_hints

        self.assertEqual(norm_token_text("Skip Test-now"), "skip_test_now")
        why = "PR #4 is stacked; pass allow_stacked_merge=True to override, or merge the parent first"
        self.assertEqual(scrub_loosening_hints(why, "fallback"), "PR #4 is stacked; merge the parent first")
        self.assertEqual(scrub_loosening_hints("use bypass gate", "PR gate blocked"), "PR gate blocked")


class TestValidators(unittest.TestCase):
    def test_full_sha_regex_accepts_40_or_64_hex_only(self):
        from factonio.foundation.validators import FULL_SHA_RE, is_full_sha, validate_full_sha

        for good in (SHA40, SHA64, SHA40.upper()):
            self.assertTrue(FULL_SHA_RE.fullmatch(good))
            self.assertTrue(is_full_sha(good))
        for bad in ("a" * 39, "a" * 41, "a" * 63, "a" * 65, "g" * 40, "", " " + SHA40, 40):
            self.assertFalse(is_full_sha(bad), repr(bad))
        self.assertEqual(validate_full_sha(SHA40.upper()), SHA40)
        for padded in (f"{SHA40}\n", f" {SHA40}", f"{SHA40}\r", f"\n{SHA64}", f"{SHA40}\x00", f"  {SHA40} "):
            with self.assertRaises(ValueError, msg=repr(padded)):
                validate_full_sha(padded)
        with self.assertRaisesRegex(ValueError, "head_sha must be a full 40- or 64-character"):
            validate_full_sha("abc1234", "head_sha")

    def test_issue_intake_accepts_64_hex_shas_consistently(self):
        from factonio.repos.issues import _validate_head_sha

        self.assertEqual(_validate_head_sha(SHA64.upper()), SHA64)
        with self.assertRaisesRegex(ValueError, "head_sha"):
            _validate_head_sha("a" * 41)

    def test_normalize_repo_and_workstreams(self):
        from factonio import repos
        from factonio.foundation import validators

        self.assertIs(repos.normalize_repo, validators.normalize_repo)
        for spec in ("Omnim-AI/Factonio", "https://github.com/Omnim-AI/Factonio.git", "git@github.com:Omnim-AI/Factonio"):
            self.assertEqual(validators.normalize_repo(spec), ("Omnim-AI/Factonio", "omnim-ai-factonio"))
        with self.assertRaises(ValueError):
            validators.normalize_repo("not a repo")
        self.assertEqual(validators.make_workstream("Acme_API", issue_number=7), "acme-api-i7")
        self.assertEqual(validators.make_workstream("acme", label="Fix: the Bug!"), "acme-fix-the-bug")
        self.assertEqual(validators.safe_workstream_dirname("A/B..c"), "a-b-c")
        self.assertEqual(validators.safe_workstream_dirname(""), "default")
        self.assertEqual(validators.validate_workstream_slug("acme-1.x"), "acme-1.x")
        for bad in ("../x", "a/b", "", "holdout-x", 3):
            with self.assertRaisesRegex(ValueError, "workstream must match"):
                validators.validate_workstream_slug(bad)

    def test_branch_pr_and_string_validators(self):
        from factonio.foundation.validators import (
            require_clean_str,
            single_line,
            stamp_token,
            validate_branch_field,
            validate_default_branch,
            validate_pr_number,
        )

        self.assertEqual(validate_default_branch("main"), "main")
        for padded in (" main", "main ", "\u00a0main", "main\u2000", " main "):
            with self.subTest(padded=padded), self.assertRaisesRegex(ValueError, "whitespace"):
                validate_default_branch(padded)
            with self.assertRaisesRegex(ValueError, "^branch must not contain whitespace"):
                validate_branch_field(padded, "branch")
        with self.assertRaisesRegex(ValueError, "^branch must not contain '..'"):
            validate_branch_field("a..b", "branch")
        for bad in (0, -1, True, 1.5, "x"):
            with self.assertRaises(ValueError):
                validate_pr_number(bad)
        self.assertEqual(validate_pr_number("12"), 12)
        with self.assertRaisesRegex(ValueError, "NUL"):
            require_clean_str("a\x00b", "title")
        with self.assertRaisesRegex(ValueError, "UTF-8"):
            require_clean_str("bad \ud800", "title")
        require_clean_str(None, "title", optional=True)
        self.assertEqual(single_line("a\n\tb\u2028c"), "a b c")
        self.assertEqual(stamp_token("x`y", "d"), "x'y")
        self.assertEqual(stamp_token(None, "unset"), "unset")

    def test_idempotency_key_and_decision_fingerprint(self):
        from factonio.foundation.validators import decision_request_fingerprint, validate_idempotency_key

        for good in ("k", "dk_0b7c-UUID.v1", "x" * 128, "café:1"):
            self.assertIs(validate_idempotency_key(good), good)
        for bad in (None, 1, "", " k", "k ", "a\tb", "\u00a0k", "k\x7f", "k\u2028", "x" * 129, "my-holdout-key", "\ud800"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "^Idempotency-Key"):
                validate_idempotency_key(bad, "Idempotency-Key")
        base = decision_request_fingerprint(decision="note", why="w", evidence={"a": 1, "b": {"c": 2}})
        self.assertRegex(base, r"\A[0-9a-f]{64}\Z")
        self.assertEqual(decision_request_fingerprint(decision=" note ", why="w", phase=None, evidence={"b": {"c": 2}, "a": 1}),
                         base)
        self.assertNotEqual(decision_request_fingerprint(decision="note", why="w2", evidence={"a": 1, "b": {"c": 2}}), base)
        with self.assertRaises(ValueError):
            decision_request_fingerprint(decision="note", evidence={"x": float("nan")})

    def test_git_ref_name_uses_the_injected_runner(self):
        from factonio.foundation.validators import validate_git_ref_name

        calls: list[list[str]] = []

        def runner(args, *, cwd):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0 if "good" in args[-1] else 1, "", "")

        validate_git_ref_name(Path("."), "good", "branch", run_git=runner)
        self.assertEqual(calls, [["check-ref-format", "refs/heads/good"], ["check-ref-format", "--branch", "good"]])
        for bad in ("@", "HEAD"):
            with self.assertRaisesRegex(ValueError, "is not a valid branch name"):
                validate_git_ref_name(Path("."), bad, "branch", run_git=lambda a, *, cwd: subprocess.CompletedProcess(a, 0))


class TestForgeFoundation(unittest.TestCase):
    def test_land_result_derives_refused_and_state_from_the_outcome(self):
        import dataclasses

        from factonio.foundation.ports import LandResult

        self.assertEqual([f.name for f in dataclasses.fields(LandResult) if not f.init], ["refused", "state"])
        landed = LandResult(ok=True, change_id=7, method="merge", merged=True, landed_sha=SHA40)
        refused = LandResult(ok=False, change_id=7, method="merge", merged=False, error="dirty")
        self.assertEqual((landed.refused, landed.state, refused.refused, refused.state),
                         (False, "MERGED", True, "REFUSED"))
        with self.assertRaises(TypeError):
            LandResult(ok=True, change_id=7, method="merge", merged=True, state="REFUSED")  # type: ignore[call-arg]

    def test_forge_host_repo_path_and_spec_parsing(self):
        from factonio.foundation.validators import parse_forge_repo_spec, validate_forge_host, validate_repo_path

        for good in ("gitlab.com", "gitlab.internal:8443", "a.b:1", "a.b:65535"):
            self.assertEqual(validate_forge_host(good), good)
        for bad in ("gitlab.internal:0", "a.b:65536", "a.b:", "a.b:08", "a.b:+1", "a.b:1:2", "https://a.b",
                    "user@a.b", "A.b", "a.b/x", " a.b", "local", None):
            with self.subTest(host=bad), self.assertRaisesRegex(ValueError, "optional :port"):
                validate_forge_host(bad)
        self.assertEqual(validate_repo_path("g/s/t/r"), "g/s/t/r")
        for bad in ("r", "g//r", "g/../r", "-g/r", "g/r ", "g/holdout", "g/r\x00"):
            with self.subTest(path=bad), self.assertRaises(ValueError):
                validate_repo_path(bad)
        with self.assertRaises(ValueError):
            validate_repo_path("a/b/c", max_segments=2)
        self.assertEqual(parse_forge_repo_spec("https://GitLab.com/G/s/R.git", default_host="gitlab.com"),
                         ("G/s/R", "g-s-r", None))
        self.assertEqual(parse_forge_repo_spec("ssh://git@h.io:2222/g/r", default_host="gitlab.com"),
                         ("g/r", "g-r", "h.io:2222"))
        self.assertEqual(parse_forge_repo_spec("g/s/r.git", default_host="gitlab.com", host="h.io"),
                         ("g/s/r", "g-s-r", "h.io"))
        with self.assertRaisesRegex(ValueError, "conflicts with the repository URL host"):
            parse_forge_repo_spec("https://h.io/g/r", default_host="gitlab.com", host="x.io")

    def test_change_ids_per_forge(self):
        from factonio.foundation.validators import validate_change_id

        self.assertEqual(validate_change_id(7), 7)
        self.assertEqual(validate_change_id("12", forge="gitlab"), 12)
        self.assertEqual(validate_change_id("feat/x", forge="local"), "feat/x")
        for bad in (0, -3, True, 2.0, "012", " 1", "x", None):
            with self.subTest(value=bad), self.assertRaisesRegex(ValueError, "positive integer on the gitlab forge"):
                validate_change_id(bad, forge="gitlab")
        self.assertEqual(validate_change_id("feat/x/y", forge="local"), "feat/x/y")
        self.assertEqual(validate_change_id("feat/x.y-1_z", forge="local"), "feat/x.y-1_z")
        for bad in ("HEAD", "@", "a..b", "-x", "x holdout", "feat\\x", "\\x", "x\\", "main~1", "main^", "@{-1}",
                    "a@{u}", "a:b", "a?", "a*", "a[b", ".x", "a/.x", "a.lock", "a.lock/b", "a.", "a\x7fb"):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                validate_change_id(bad, forge="local")
        with self.assertRaisesRegex(ValueError, "unknown forge 'bitbucket'"):
            validate_change_id(1, forge="bitbucket")

    def test_registry_rejects_duplicates_and_resolves_forges(self):
        from factonio.foundation.registries import (
            FORGE_REGISTRY,
            Registry,
            UnknownAdapterError,
            infer_forge_from_url_host,
            resolve_repo_forge_id,
        )

        reg: Registry[object] = Registry("demo")
        first = object()
        self.assertIs(reg.register("one", first), first)
        with self.assertRaisesRegex(ValueError, "duplicate demo adapter id 'one'"):
            reg.register("one", object())
        with self.assertRaisesRegex(ValueError, "conflicting demo adapter"):
            reg.register_once("one", 3)
        self.assertIs(reg.register_once("one", object()), first)
        with self.assertRaises(UnknownAdapterError):
            reg.get("two")
        self.assertEqual((reg.ids(), reg.has("one"), reg.has(["one"])), (("one",), True, False))
        self.assertEqual(sorted(FORGE_REGISTRY.ids()), ["github", "gitlab", "local"])
        self.assertEqual(resolve_repo_forge_id({"repo": "a/b"}), "github")
        self.assertEqual(resolve_repo_forge_id({"repo": "local/x"}), "local")
        self.assertEqual(resolve_repo_forge_id({"repo": "a/b", "local_only": True}), "local")
        self.assertEqual(resolve_repo_forge_id({"repo": "a/b", "forge": "gitlab"}), "gitlab")
        with self.assertRaisesRegex(ValueError, "forge must be one of github, gitlab, local"):
            resolve_repo_forge_id({"forge": "GitHub"})
        self.assertEqual([infer_forge_from_url_host(h) for h in ("github.com", "gitlab.com", "ghe.io", None)],
                         ["github", "gitlab", None, None])


class TestHarnessGlobs(unittest.TestCase):
    def test_glob_matches_linear_nfa_agrees_with_regex(self):
        from factonio.harness import schema as hs

        cases = [
            ("**/a/**/b/*.py", "a/b/x.py", True), ("**/a/**/b/*.py", "p/a/q/r/b/x.py", True),
            ("**/a/**/b/*.py", "a/b/c/x.py", False), ("**/a/**/b/*.py", "xa/b/x.py", False),
            ("*/*/*", "a/b/c", True), ("*/*/*", "a/b", False), ("*/*/*", "a/b/c/d", False),
            ("a*b*c*d", "axbyczd", True), ("a*b*c*d", "ab/cd", False), ("a?*?*?", "abcde", True),
            ("a?*?*?", "a/cde", False), ("**/*.md*", "x/y/z.md", True), ("x/**/*/*.py", "x/a/b.py", True),
            ("*/*/*", "a\nb/c/d\ne", True), ("**/n/*/*", "q\n/n/a/b", True), ("lit*/x*/y*", "lit/x/z", False),
            ("**/**/*/*", "a/b", True), ("*" * 3 + "/a/*/*", "z/a/b/c", True), ("*a" * 50 + "b", "a" * 500, False),
        ]
        for pattern, path, expected in cases:
            self.assertIs(hs.glob_matches(pattern, path), expected, (pattern, path))
            tokens = hs.glob_tokens(pattern)
            if hs._star_count(tokens) <= hs.MAX_GLOB_WILDCARDS:
                self.assertIs(hs._nfa_glob_match(tokens, path), hs.glob_to_regex(pattern).fullmatch(path) is not None)

    def test_manifest_rejects_over_wildcard_globs_everywhere(self):
        from factonio.harness import schema as hs

        bad = "*a" * 12 + "b"
        self.assertEqual(hs.validate_glob_pattern("*/*.py"), hs.glob_tokens("*/*.py"))
        with self.assertRaisesRegex(ValueError, "more than 8 wildcards"):
            hs.validate_glob_pattern(bad)
        from tests._harness_fixtures import _formal

        base: dict[str, Any] = {"schema_version": 3, "hooks": []}
        visual = {"name": "vd", "kind": "visual_diff", "command": "true", "baseline_paths": [bad]}
        manifests = {
            "feature_map": {**base, "feature_map": [{"id": "f", "paths": ["src/*.py", bad]}]},
            "covers": {**base, "hooks": [_formal("fs", [bad], SHA40)]},
            "baseline_paths": {**base, "hooks": [visual]},
        }
        for where, manifest in manifests.items():
            errors = hs.validate_manifest(manifest)
            self.assertTrue(any("more than 8 wildcards" in e for e in errors), (where, errors))
        ok = {**base, "feature_map": [{"id": "f", "paths": ["src/**/*.py"]}]}
        self.assertFalse([e for e in hs.validate_manifest(ok) if "wildcards" in e])


class TestGitCli(unittest.TestCase):
    def test_injectable_runner_and_read_only_flag(self):
        from factonio.foundation import git_cli

        seen: list[tuple[list[str], dict]] = []

        def runner(argv, **kwargs):
            seen.append((argv, kwargs))
            return subprocess.CompletedProcess(argv, 0, "out", "")

        with git_cli.use_runner(runner):
            git_cli.run_git_ro(["status"], cwd="/tmp")
            git_cli.run_gh(["pr", "view", "1"])
            git_cli.run_git(["apply"], cwd=Path("/tmp"), input_text="patch", timeout=5)
        self.assertEqual([argv for argv, _ in seen],
                         [["git", "--no-optional-locks", "status"], ["gh", "pr", "view", "1"], ["git", "apply"]])
        self.assertEqual(seen[0][1]["cwd"], "/tmp")
        self.assertIsNone(seen[1][1]["cwd"])
        self.assertEqual((seen[2][1]["input"], seen[2][1]["timeout"], seen[2][1]["check"]), ("patch", 5, False))
        explicit = git_cli.run_gh(["auth"], runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 3, "", "x"))
        self.assertEqual(explicit.returncode, 3)

    def test_github_com_calls_scrub_an_ambient_gh_host(self):
        from factonio.foundation import git_cli

        envs: list[Any] = []

        def runner(argv, **kwargs):
            envs.append(kwargs.get("env"))
            return subprocess.CompletedProcess(argv, 0, "", "")

        with mock.patch.dict(os.environ, {"GH_HOST": "evil.example.com"}):
            for host in (None, "github.com", "GitHub.com", ""):
                git_cli.run_gh(["api", "user"], runner=runner, host=host)
            git_cli.run_gh(["api", "user"], runner=runner, host="ghe.example.com")
            self.assertEqual(os.environ["GH_HOST"], "evil.example.com")  # the parent env is never mutated
        for env in envs[:4]:
            self.assertIsInstance(env, dict)
            self.assertNotIn("GH_HOST", env)
        self.assertEqual(envs[4]["GH_HOST"], "ghe.example.com")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GH_HOST", None)
            git_cli.run_gh(["api", "user"], runner=runner)
        self.assertIsNone(envs[5])

    def test_glab_always_pins_gitlab_host_to_gitlab_com_or_the_self_managed_host(self):
        from factonio.foundation import git_cli

        envs: list[Any] = []

        def runner(argv, **kwargs):
            envs.append((argv, kwargs.get("env")))
            return subprocess.CompletedProcess(argv, 0, "", "")

        with mock.patch.dict(os.environ, {"GITLAB_HOST": "evil.example.com", "GITLAB_API_HOST": "evil.example.com"}):
            for host in (None, "gitlab.com", "GitLab.com", ""):
                git_cli.run_glab(["api", "user"], runner=runner, host=host)
            git_cli.run_glab(["api", "user"], runner=runner, host="gitlab.internal:8443")
            self.assertEqual(os.environ["GITLAB_HOST"], "evil.example.com")
        self.assertEqual(envs[0][0], ["glab", "api", "user"])
        for key in ("GITLAB_HOST", "GITLAB_API_HOST"):
            self.assertEqual([env[key] for _, env in envs], ["gitlab.com"] * 4 + ["gitlab.internal:8443"])
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GITLAB_HOST", None)
            with git_cli.use_runner(runner):
                git_cli.run_glab(["version"])
        self.assertEqual(envs[5][1]["GITLAB_HOST"], "gitlab.com")

    def test_capture_errors_never_raises(self):
        from factonio.foundation import git_cli

        def boom(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, 1)

        with self.assertRaises(subprocess.TimeoutExpired):
            git_cli.run_git(["log"], cwd=".", runner=boom)
        proc = git_cli.run_git_ro(["log"], cwd=".", runner=boom, capture_errors=True)
        self.assertEqual(proc.returncode, 128)
        self.assertIn("timed out", proc.stderr)
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(git_cli.is_git_repo(Path(tmp) / "missing"))

    def test_repos_seams_still_route_through_patchable_wrappers(self):
        from factonio import repos

        fake = mock.Mock(return_value=subprocess.CompletedProcess([], 1, "", "nope"))
        with mock.patch("factonio.repos._run_gh", fake):
            info = repos.inspect_github_repo("o/r")
        self.assertTrue(fake.called)
        self.assertEqual(info.get("default_branch"), "main")

    def test_parse_status_z_skips_rename_sources(self):
        from factonio.foundation import git_cli
        from factonio import repos

        self.assertIs(repos.parse_status_z, git_cli.parse_status_z)
        text = "R  new.txt\0old.txt\0 M a b.py\0?? x\0!! build/\0"
        self.assertEqual(git_cli.parse_status_z(text), [("R ", "new.txt"), (" M", "a b.py"), ("??", "x"), ("!!", "build/")])

    def test_hidden_index_entries_flags_gitlinks_and_status_hiding_flags(self):
        from factonio.foundation.git_cli import hidden_index_entries

        oid = "0" * 40
        raw = (f"H 100644 {oid} 0\ta b.py\0H 160000 {oid} 0\tnested\0h 100644 {oid} 0\tassumed\0"
               f"S 100644 {oid} 0\tskipped\0H 120000 {oid} 0\tlink\0garbage\0").encode()
        self.assertEqual(hidden_index_entries(raw), ["nested", "assumed", "skipped", "garbage"])
        self.assertEqual(hidden_index_entries(f"H 100644 {oid} 0\tok\0".encode()), [])
        self.assertEqual(hidden_index_entries(b""), [])

    def test_pinned_git_env_drops_every_inherited_git_variable_and_pins_the_storage(self):
        from factonio.foundation.git_cli import pinned_git_env

        base = {"PATH": "/bin", "GIT_DIR": "/evil", "GIT_INDEX_FILE": "/evil/i", "GIT_TRACE": "1",
                "GIT_CONFIG_GLOBAL": "/evil/cfg", "GIT_EXEC_PATH": "/evil/x", "GH_TOKEN": "t"}
        env = pinned_git_env("/r", "/r/.git/worktrees/w", "/r/.git", base=base)
        self.assertEqual({k: v for k, v in env.items() if k.startswith("GIT_")}, {
            "GIT_DIR": "/r/.git/worktrees/w", "GIT_WORK_TREE": "/r", "GIT_COMMON_DIR": "/r/.git",
            "GIT_INDEX_FILE": "/r/.git/worktrees/w/index", "GIT_OBJECT_DIRECTORY": "/r/.git/objects",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": "", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ATTR_NOSYSTEM": "1", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1",
            "GIT_CEILING_DIRECTORIES": "/"})
        self.assertEqual((env["PATH"], "GH_TOKEN" in env), ("/bin", False))

    def test_prove_storage_accepts_only_self_contained_real_storage(self):
        from factonio.foundation import git_storage as gs
        from tests._harness_fixtures import _commit_all, _git

        with tempfile.TemporaryDirectory() as tmp:
            top = Path(os.path.realpath(tmp))
            root = top / "r"
            root.mkdir()
            _git(root, "init", "-q")
            (root / "a").write_text("a\n")
            _commit_all(root, "i")
            tree = root / ".worktrees" / "w"
            _git(root, "worktree", "add", "-q", str(tree))
            r, t, common = str(root), str(tree), str(root / ".git")
            self.assertEqual(gs.prove_storage(r, r), (r, common, common))
            self.assertEqual(gs.prove_storage(t, r), (t, str(root / ".git" / "worktrees" / "w"), common))
            for checkout, base in ((r + "/", r), ("r", "r"), (t, t), (str(top), r)):
                self.assertIsNone(gs.prove_storage(checkout, base), (checkout, base))
            entry = root / ".git" / "worktrees" / "w"
            for rel, text in (("gitdir", "/elsewhere/.git\n"), ("commondir", "/elsewhere\n")):
                saved = (entry / rel).read_text()
                (entry / rel).write_text(text)
                self.assertIsNone(gs.prove_storage(t, r), rel)
                (entry / rel).write_text(saved)
            (tree / ".git").write_text("gitdir: /elsewhere\n")
            self.assertIsNone(gs.prove_storage(t, r))
            (top / "alias").symlink_to(root)
            self.assertIsNone(gs.prove_storage(str(top / "alias"), str(top / "alias")))
            self.assertTrue(gs.symlink_free(r + "/missing/tail"))
            self.assertFalse(gs.symlink_free(str(top / "alias" / "x")))
            with mock.patch.object(gs, "MAX_STORAGE_ENTRIES", 5):
                self.assertIsNone(gs.prove_storage(r, r))
            (root / ".git" / "config.worktree").write_text('[includeIf "gitdir:/"]\n\tpath = /x\n')
            self.assertIsNone(gs.prove_storage(r, r))
            (root / ".git" / "config.worktree").unlink()
            with mock.patch("os.scandir", side_effect=PermissionError):
                self.assertIsNone(gs.prove_storage(r, r))
            self.assertEqual(gs.prove_storage(r, r), (r, common, common))
            (tree / ".git").write_text(f"gitdir: {root / '.git' / 'worktrees' / 'w'}\n")
            self.assertEqual(gs.prove_storage(t, r), (t, str(root / ".git" / "worktrees" / "w"), common))
            outside = top / "outside"
            (root / ".git" / "worktrees").rename(outside)
            (root / ".git" / "worktrees").symlink_to(outside)
            with mock.patch("builtins.open", wraps=open) as opened:
                self.assertIsNone(gs.prove_storage(t, r))
            self.assertEqual([c.args[0] for c in opened.call_args_list if str(c.args[0]).startswith(common)], [])

    def test_inert_status_paths_keeps_raw_names_distinct_and_refuses_a_staged_gitlink_deletion(self):
        from factonio.foundation.git_cli import head_gitlinks, inert_status_paths
        from tests._harness_fixtures import _commit_all, _git

        oid = "0" * 40
        raw = f"100644 blob {oid}\ta\x00160000 commit {oid}\tsub\x00120000 blob {oid}\tl\0garbage\0".encode()
        self.assertEqual(head_gitlinks(raw), ["sub", "garbage"])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp)) / "r"
            root.mkdir()
            _git(root, "init", "-q")
            names = [os.fsdecode(b"a\xffb"), os.fsdecode(b"a\xfeb"), "a\\xffb", "c\\d"]
            for name in names:
                (root / name).write_text("x\n")
            _commit_all(root, "i")
            for name in names:
                (root / name).write_text("y\n")
            r, common = str(root), str(root / ".git")
            self.assertEqual(inert_status_paths(r, common, common), (b"a\\xffb", b"a\xfeb", b"a\xffb", b"c\\d"))
            _commit_all(root, "j")
            self.assertEqual(inert_status_paths(r, common, common), ())
            _git(root, "update-index", "--add", "--cacheinfo",
                 f"160000,{_git(root, 'rev-parse', 'HEAD')},sub")
            _git(root, "commit", "-q", "-m", "gitlink")
            _git(root, "rm", "-q", "--cached", "sub")  # staged: status --ignore-submodules=all would show nothing
            with self.assertRaises(RuntimeError):
                inert_status_paths(r, common, common)

    def test_dirty_status_entries_tolerates_only_untracked_top_level_worktrees(self):
        from factonio.foundation.git_cli import MANAGED_WORKTREES_DIR, dirty_status_entries

        self.assertEqual(MANAGED_WORKTREES_DIR, ".worktrees")
        clean = ("", "?? .worktrees/\0", "?? .worktrees\0", "?? .worktrees/t_abc/\0", "?? .worktrees/t_a/b c.py\0",
                 "?? .worktrees/\0?? .worktrees/t_b/x\0")
        for status in clean:
            with self.subTest(status=status):
                self.assertEqual(dirty_status_entries(status), [])
        dirty = {
            "?? .worktreesx\0": [("??", ".worktreesx")],
            "?? .worktrees-old/\0": [("??", ".worktrees-old/")],
            "?? sub/.worktrees/x\0": [("??", "sub/.worktrees/x")],
            "?? ./.worktrees/x\0": [("??", "./.worktrees/x")],
            "?? .Worktrees/x\0": [("??", ".Worktrees/x")],
            "A  .worktrees/x\0": [("A ", ".worktrees/x")],
            " M .worktrees/x\0": [(" M", ".worktrees/x")],
            "!! .worktrees/\0": [("!!", ".worktrees/")],
            "R  .worktrees/new\0old\0": [("R ", ".worktrees/new")],
            "?? .worktrees/t\0 M a.py\0?? b\0": [(" M", "a.py"), ("??", "b")],
        }
        for status, expected in dirty.items():
            with self.subTest(status=status):
                self.assertEqual(dirty_status_entries(status), expected)

    def test_git_err_formats_detail(self):
        from factonio.foundation.git_cli import git_err

        self.assertEqual(git_err(subprocess.CompletedProcess([], 2, "", " bad \n"), "fetch"), "git fetch failed: bad")
        self.assertEqual(git_err(subprocess.CompletedProcess([], 2, "", ""), "fetch"), "git fetch failed: exit 2")

    def test_clean_git_env_strips_every_repository_location_override(self):
        from factonio.foundation import git_cli

        base = {k: "/elsewhere" for k in git_cli.GIT_LOCATION_ENV_VARS} | {"PATH": "/bin", "GIT_AUTHOR_NAME": "a"}
        self.assertEqual(git_cli.clean_git_env(base), {"PATH": "/bin", "GIT_AUTHOR_NAME": "a"})
        self.assertEqual(len(git_cli.GIT_LOCATION_ENV_VARS), 8)
        with mock.patch.dict(os.environ, {"GIT_DIR": "/x/.git", "GIT_WORK_TREE": "/x"}):
            self.assertTrue({"GIT_DIR", "GIT_WORK_TREE"}.isdisjoint(git_cli.clean_git_env()))

    def test_run_process_captured_digests_raw_bytes_and_tails_decoded_text(self):
        import hashlib

        from factonio.foundation import git_cli

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"GH_TOKEN": "s3cr3t"}):
            res = git_cli.run_process_captured(r"printf 'ab\r\n\377'; printf 0123456789 >&2; exit 3", tmp, 10,
                                               max_output_chars=4)
            env = git_cli.run_process_captured(["sh", "-c", 'printf %s "${GH_TOKEN-none}${X-}"'], Path(tmp), 10)
            given = git_cli.run_process_captured(["sh", "-c", 'printf %s "$X"'], tmp, 10, {"X": "1"})
            missing = git_cli.run_process_captured(["true"], Path(tmp) / "gone", 10)
            (Path(tmp) / "noexec").write_text("#!/bin/sh\n", encoding="utf-8")
            (Path(tmp) / "noexec").chmod(0o644)
            denied = git_cli.run_process_captured([str(Path(tmp) / "noexec")], tmp, 10)
        self.assertEqual((res["exit_code"], res["ok"], res["timed_out"]), (3, False, False))
        self.assertEqual(res["stdout_sha256"], hashlib.sha256(b"ab\r\n\xff").hexdigest())
        self.assertEqual((res["stdout"], res["stderr"]), ("...b\r\n\ufffd", "...6789"))
        self.assertEqual(res["stderr_sha256"], hashlib.sha256(b"0123456789").hexdigest())
        self.assertEqual(sorted(res), ["command", "duration_s", "exit_code", "ok", "stderr", "stderr_sha256", "stdout",
                                       "stdout_sha256", "timed_out"])
        self.assertEqual((env["stdout"], env["ok"], given["stdout"]), ("none", True, "1"))
        self.assertEqual((missing["exit_code"], missing["ok"], missing["stdout"]), (127, False, ""))
        self.assertEqual((denied["exit_code"], denied["ok"]), (126, False))
        self.assertIn("Permission denied", denied["stderr"])

    def test_run_process_captured_kills_the_process_group_on_timeout(self):
        from factonio.foundation import git_cli

        with tempfile.TemporaryDirectory() as tmp:
            started = time.monotonic()
            res = git_cli.run_process_captured("sleep 30 & sleep 30", tmp, 0.3)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual((res["exit_code"], res["ok"], res["timed_out"], res["stderr"]),
                         (None, False, True, "Timed out after 0.3s"))

    def test_run_process_captured_survives_escaped_pipe_holders(self):
        from factonio.foundation import git_cli

        proc = mock.Mock(returncode=0, stdout=mock.Mock(), stderr=mock.Mock())
        proc.communicate.side_effect = [subprocess.TimeoutExpired("x", 1), subprocess.TimeoutExpired("x", 5)]
        fake = mock.Mock(Popen=mock.Mock(return_value=proc), TimeoutExpired=subprocess.TimeoutExpired)
        with mock.patch.object(git_cli, "kill_process_tree") as kill:
            res = git_cli.run_process_captured(["x"], "/", 1, {}, popen_mod=fake)
        kill.assert_called_once_with(proc)
        self.assertEqual((res["stdout"], res["stderr"], res["timed_out"]), ("", "Timed out after 1s", True))
        self.assertIs(fake.Popen.call_args.kwargs["shell"], False)
        self.assertEqual(fake.Popen.call_args.kwargs["env"], {})
        proc.stdout.close.assert_called_once_with()
        proc.wait.assert_called_once_with()


def _make_db(path: Path, rows: int = 0) -> None:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE items (id TEXT PRIMARY KEY, v INTEGER)")
    conn.executemany("INSERT INTO items VALUES (?, ?)", [(f"t{i}", i) for i in range(rows)])
    conn.commit()
    conn.close()


class TestStoreKanban(unittest.TestCase):
    def test_read_only_uri_survives_question_mark_and_hash_in_path(self):
        from factonio.foundation.store_kanban import open_kanban_ro

        with tempfile.TemporaryDirectory() as tmp:
            weird = Path(tmp) / "board?x=1#frag dir"
            weird.mkdir()
            db = weird / "kanban.db"
            _make_db(db, rows=3)
            conn = open_kanban_ro(db)
            self.assertIsNotNone(conn)
            assert conn is not None
            with conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) AS n FROM items").fetchone()["n"], 3)
                with self.assertRaises(sqlite3.OperationalError):
                    conn.execute("INSERT INTO items VALUES ('z', 9)")
            conn.close()
            self.assertEqual(sorted(p.name for p in weird.iterdir()), ["kanban.db"], "nothing created beside the db")

    def test_absent_and_non_regular_paths(self):
        from factonio.foundation.store_kanban import open_kanban_ro

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertIsNone(open_kanban_ro(root / "missing.db"))
            self.assertIsNone(open_kanban_ro(root / "missing.db", strict=True))
            self.assertFalse((root / "missing.db").exists())
            self.assertIsNone(open_kanban_ro(root), "lenient mode treats a directory as absent")
            with self.assertRaisesRegex(sqlite3.OperationalError, "is not a regular file"):
                open_kanban_ro(root, strict=True)
            dangling = root / "dangling.db"
            os.symlink(root / "nowhere.db", dangling)
            with self.assertRaisesRegex(sqlite3.OperationalError, "cannot stat"):
                open_kanban_ro(dangling, strict=True)
            garbage = root / "garbage.db"
            garbage.write_bytes(b"not sqlite" * 50)
            conn = open_kanban_ro(garbage, strict=True)
            assert conn is not None
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute("SELECT * FROM sqlite_master").fetchall()
            conn.close()

    def test_chunked_in_query_handles_more_than_500_ids(self):
        from factonio.foundation.store_kanban import chunked_in_query

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "k.db"
            _make_db(db, rows=1300)
            conn = sqlite3.connect(db)
            statements: list[str] = []
            conn.set_trace_callback(statements.append)
            ids = [f"t{i}" for i in range(1200)] + ["missing"]
            rows = chunked_in_query(
                conn, "SELECT id FROM items WHERE v >= ? AND id IN ({placeholders}) AND v < ?", ids,
                prefix_params=(10,), suffix_params=(1100,),
            )
            self.assertEqual(sorted(r[0] for r in rows), sorted(f"t{i}" for i in range(10, 1100)))
            self.assertEqual(len([s for s in statements if s.startswith("SELECT")]), 3)
            self.assertEqual(chunked_in_query(conn, "SELECT id FROM items WHERE id IN ({placeholders})", []), [])
            with self.assertRaises(ValueError):
                chunked_in_query(conn, "SELECT 1 WHERE 1 IN ({placeholders})", [1], chunk_size=0)
            conn.close()

    def test_resolve_kanban_db_path_honors_pinned_env(self):
        from factonio.foundation.store_kanban import resolve_kanban_db_path

        with isolated_hermes_home(stores=True) as home:
            pinned = home / "pinned" / "board.db"
            with mock.patch.dict(os.environ, {"HERMES_KANBAN_DB": str(pinned)}):
                self.assertEqual(resolve_kanban_db_path(), pinned)
                with mock.patch.dict(sys.modules, {"hermes_cli.kanban_db": None}):
                    self.assertEqual(resolve_kanban_db_path(), pinned)
            with mock.patch.dict(sys.modules, {"hermes_cli.kanban_db": None}):
                os.environ.pop("HERMES_KANBAN_DB", None)
                self.assertEqual(resolve_kanban_db_path(), home / "kanban.db")

    def test_query_workstreams_cards_batches_on_one_reused_connection(self):
        from factonio.foundation.store_kanban import open_kanban_ro, query_workstream_cards, query_workstreams_cards, read_snapshot

        with isolated_hermes_home() as tmp:
            db = Path(tmp) / "kanban.db"
            conn = sqlite3.connect(db)
            conn.executescript(
                "CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, assignee TEXT, status TEXT, tenant TEXT,"
                " session_id TEXT, skills TEXT, model_override TEXT, provider_override TEXT, block_kind TEXT,"
                " created_at REAL, started_at REAL, completed_at REAL, result TEXT, body TEXT,"
                " last_failure_error TEXT);"
                "CREATE TABLE task_runs (id INTEGER PRIMARY KEY, task_id TEXT, started_at REAL, ended_at REAL,"
                " outcome TEXT, metadata TEXT);"
            )
            for i, (tenant, assignee, status) in enumerate([("t1", "factonio", "done"), ("t2", "factonio", "archived"),
                                                            ("t1", "factonio", "running"), ("t1", "other", "done")]):
                conn.execute("INSERT INTO tasks (id, title, assignee, status, tenant, created_at, last_failure_error)"
                             " VALUES (?, 'x', ?, ?, ?, ?, 'err')", (f"c{i}", assignee, status, tenant, 10 - i))
            conn.execute("INSERT INTO task_runs (task_id, outcome) VALUES ('c2', 'completed')")
            conn.commit()
            conn.close()
            shared = open_kanban_ro(db, strict=True)
            assert shared is not None
            state, tasks, runs = query_workstreams_cards(db, workstreams=["t2", "t1", "t9"], conn=shared,
                                                         include_card_fields=True)
            self.assertEqual(state, "ok")
            self.assertEqual({t: [r["id"] for r in rows] for t, rows in tasks.items()},
                             {"t1": ["c2", "c0"], "t2": ["c1"], "t9": []})
            self.assertEqual(tasks["t1"][0]["last_failure_error"], "err")
            self.assertEqual(list(runs), ["c2"])
            self.assertEqual(query_workstream_cards(db, workstream="t2", conn=shared)[1][0]["status"], "archived")
            self.assertNotIn("session_id", query_workstreams_cards(db, workstreams=["t1"])[1]["t1"][0])
            self.assertEqual(shared.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 4, "reused conn stays open")
            with read_snapshot(shared):
                self.assertTrue(shared.in_transaction)
                with read_snapshot(shared):  # nested: reuses the outer transaction
                    query_workstreams_cards(db, workstreams=["t1"], conn=shared)
                self.assertTrue(shared.in_transaction)
            self.assertFalse(shared.in_transaction)
            with self.assertRaises(RuntimeError), read_snapshot(shared):
                raise RuntimeError
            self.assertFalse(shared.in_transaction)
            shared.close()
            self.assertEqual(query_workstreams_cards(db, workstreams=[]), ("ok", {}, {}))
            self.assertEqual(query_workstreams_cards(Path(tmp) / "nope.db", workstreams=["t1"]), ("missing", {}, {}))
            broken = sqlite3.connect(":memory:")
            self.assertEqual(query_workstreams_cards(db, workstreams=["t1"], conn=broken), ("unreadable", {}, {}))
            broken.close()
            with self.assertRaises(ValueError):
                query_workstreams_cards(db, workstreams=["t1", None])  # type: ignore[list-item]
            with self.assertRaisesRegex(ValueError, "workstreams must be strings"):
                query_workstreams_cards(db, workstreams=["t1", []])  # type: ignore[list-item]

    def test_table_columns_and_select_list(self):
        from factonio.foundation.store_kanban import select_list, table_columns

        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE t (a, b)")
        self.assertEqual(table_columns(conn, "t"), {"a", "b"})
        self.assertEqual(table_columns(conn, "missing"), set())
        self.assertEqual(select_list(("a", "c"), {"a", "b"}), "a, NULL AS c")
        conn.close()

    def test_hermes_tenant_contract_translates_to_workstream(self):
        from factonio.config.config import kanban_spawn_lock
        from factonio.foundation import store_kanban as sk

        self.assertEqual(sk.select_list(("id", "workstream"), {"id", "tenant"}), "id, tenant AS workstream")
        self.assertEqual(sk.select_list(("workstream",), {"id"}), "NULL AS workstream")
        self.assertEqual(sk.select_list(("workstream",), {"workstream", "tenant"}), "workstream")
        for task, want in (({"workstream": " ws-a "}, "ws-a"), ({"tenant": "ws-b"}, "ws-b"),
                           ({"workstream": None, "tenant": "ws-b"}, ""), ({}, "")):
            self.assertEqual(sk.task_workstream(task), want)
        with mock.patch.dict(os.environ, {"HERMES_TENANT": "ws-env"}):
            self.assertEqual(sk.resolve_env_workstream(), "ws-env")
        with mock.patch.dict(os.environ, {"HERMES_TENANT": ""}):
            self.assertIsNone(sk.resolve_env_workstream())
        with isolated_hermes_home(stores=True) as home:
            db = home / "kanban.db"
            with kanban_spawn_lock(db), sk.open_board() as conn:
                tid = sk.create_workstream_task(conn, workstream="ws-a", title="[build] x", assignee="factonio")
            with contextlib.closing(sqlite3.connect(db)) as raw:
                self.assertEqual(raw.execute("SELECT tenant FROM tasks WHERE id = ?", (tid,)).fetchone(), ("ws-a",))
            state, tasks, _ = sk.query_workstream_cards(db, workstream="ws-a")
            self.assertEqual((state, [(t["id"], t["workstream"]) for t in tasks]), ("ok", [(tid, "ws-a")]))
            self.assertNotIn("tenant", tasks[0])
            self.assertEqual(sk.query_workstream_cards(db, workstream="ws-b")[1], [])

    def test_create_workstream_task_forwards_reasoning_effort_strictly(self):
        from hermes_cli import kanban_db as kb

        from factonio.config.config import kanban_spawn_lock
        from factonio.foundation import store_kanban as sk

        with isolated_hermes_home(stores=True) as home:
            db = home / "kanban.db"
            with kanban_spawn_lock(db), sk.open_board() as conn:
                set_id = sk.create_workstream_task(conn, workstream="ws", title="a", reasoning_effort=" XHigh ")
                unset_id = sk.create_workstream_task(conn, workstream="ws", title="b", reasoning_effort="  ")
                for bad in ("hgih", True, 0, ["high"]):
                    with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "accepted levels"):
                        sk.create_workstream_task(conn, workstream="ws", title="c", reasoning_effort=bad)
                self.assertEqual((kb.get_task(conn, set_id).reasoning_effort, kb.get_task(conn, unset_id).reasoning_effort),
                                 ("xhigh", None))
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 2)
                self._old_and_new_hermes(kb, sk, conn)

    def _old_and_new_hermes(self, kb: Any, sk: Any, conn: Any) -> None:
        calls: list[dict[str, Any]] = []

        def old_create_task(conn: Any, *, tenant: str, title: str) -> str:  # a Hermes without reasoning_effort
            calls.append({"tenant": tenant, "title": title})
            return "t_old"

        def new_create_task(conn: Any, **kwargs: Any) -> str:
            calls.append(kwargs)
            return "t_new"

        with mock.patch.object(kb, "create_task", old_create_task):
            self.assertEqual(sk.create_workstream_task(conn, workstream="ws", title="x", reasoning_effort=None), "t_old")
            with self.assertRaisesRegex(ValueError, "upgrade Hermes or unset reasoning_effort"):
                sk.create_workstream_task(conn, workstream="ws", title="y", reasoning_effort="high")
            with self.assertRaisesRegex(ValueError, "upgrade Hermes"):
                sk.require_reasoning_effort_support([None, "low"])
            sk.require_reasoning_effort_support([None, ""])
        with mock.patch.object(kb, "create_task", new_create_task):
            sk.create_workstream_task(conn, workstream="ws", title="z", reasoning_effort="MAX")
        self.assertEqual(calls, [{"tenant": "ws", "title": "x"},
                                 {"tenant": "ws", "title": "z", "reasoning_effort": "max"}])


class TestAutoSubscribe(unittest.TestCase):
    def _subs(self, conn: sqlite3.Connection) -> list[tuple]:
        return [tuple(r) for r in conn.execute(
            "SELECT platform, chat_id, thread_id, notifier_profile FROM kanban_notify_subs ORDER BY platform, chat_id")]

    def test_subscribes_the_calling_session_once_through_public_hermes_apis(self):
        from hermes_cli.kanban_db_connect import connect_closing

        from factonio.foundation.store_kanban import auto_subscribe_task

        gateway = {"HERMES_SESSION_PLATFORM": "telegram", "HERMES_SESSION_CHAT_ID": "c1",
                   "HERMES_SESSION_THREAD_ID": "7", "HERMES_SESSION_PROFILE": "owner"}
        with isolated_hermes_home(stores=True) as home, mock.patch.dict(sys.modules, {"tools.kanban_tools": None}), \
                connect_closing(db_path=home / "kanban.db") as conn:
            conn.execute("INSERT INTO tasks (id, title, assignee, status, created_at) VALUES ('t_1', 'x', 'a', 'ready', 1)")
            self.assertFalse(auto_subscribe_task(conn, "t_1"), "CLI / cron: no session, no row")
            with mock.patch.dict(os.environ, {"HERMES_SESSION_ID": "cli-1"}):
                self.assertFalse(auto_subscribe_task(conn, "t_1"), "HERMES_SESSION_ID is never a target")
            with mock.patch.dict(os.environ, gateway):
                self.assertTrue(auto_subscribe_task(conn, "t_1"))
                self.assertTrue(auto_subscribe_task(conn, "t_1"), "idempotent")
            with mock.patch.dict(os.environ, {"HERMES_SESSION_KEY": "tui-key"}):
                self.assertTrue(auto_subscribe_task(conn, "t_1"))
            self.assertTrue(auto_subscribe_task(conn, "t_1", session_id="sess-9"), "explicit session_id fallback")
            self.assertEqual(self._subs(conn), [("local", "sess-9", "", "default"), ("telegram", "c1", "7", "owner"),
                                                ("tui", "tui-key", "", "default")])
            (home / "config.yaml").write_text("kanban:\n  auto_subscribe_on_create: false\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"HERMES_SESSION_KEY": "other"}):
                self.assertFalse(auto_subscribe_task(conn, "t_1"), "kanban.auto_subscribe_on_create: false")
            self.assertEqual(len(self._subs(conn)), 3)


class TestVerificationExtract(unittest.TestCase):
    def test_metrics_and_orchestrator_re_export_verification(self):
        from factonio import metrics, orchestrator
        from factonio.verification import panel as verification

        for name in ("classify_phase", "parse_panel_tag", "parse_arena_tag", "parse_workstream_mode",
                     "aggregate_panel_verdicts", "summarize_panel", "load_panel_lanes", "expected_panel_lane_ids",
                     "local_branch_verification_status", "card_targets", "extract_local_target",
                     "local_target_from_metadata", "card_verdict"):
            self.assertIs(getattr(metrics, name), getattr(verification, name), name)
        self.assertIs(orchestrator.aggregate_panel_verdicts, verification.aggregate_panel_verdicts)
        self.assertIs(metrics._card_targets, verification.card_targets)
        for name in ("run_data_dir", "spec_file_path", "acceptance_file_path", "holdout_dir_path", "design_dir_path",
                     "investigation_report_path"):
            self.assertIs(getattr(orchestrator, name), getattr(__import__("factonio.config.config", fromlist=[name]), name))

    def test_acceptance_file_path_sits_beside_spec_md(self):
        from factonio.config.config import acceptance_file_path, run_data_dir, spec_file_path

        with isolated_hermes_home(stores=True):
            path = acceptance_file_path("acme-svc-i7")
            self.assertEqual(path, run_data_dir("acme-svc-i7") / "acceptance.md")
            self.assertEqual(path.parent, spec_file_path("acme-svc-i7").parent)
            self.assertFalse(path.exists())

    def test_tags_targets_and_verdicts(self):
        from factonio.verification.panel import (
            card_targets,
            card_verdict,
            classify_phase,
            local_target_from_metadata,
            parse_arena_tag,
            parse_panel_tag,
        )

        body = (
            "- Repository: `o/r`\n"
            f"- Local branch target: `feat/x` (base=`main`, head=`{SHA40}`)\n"
            "- Verification panel: `vp_ab12` (rigor=`high`, vendor=`openai`, model=`gpt-5`)\n"
        )
        task = {"title": "[verify:diff] o/r@feat/x", "skills": json.dumps(["factonio:verify-diff"]), "body": body}
        self.assertEqual(classify_phase(task), "verify-code")
        self.assertEqual(parse_panel_tag(body), {"panel_id": "vp_ab12", "rigor": "high", "vendor": "openai", "model": "gpt-5"})
        pr, local = card_targets(task, [])
        self.assertIsNone(pr)
        self.assertEqual((local["branch"], local["head_sha"], local["repo"], local["source"]), ("feat/x", SHA40, "o/r", "card"))
        upper = body.replace(SHA40, SHA40.upper())
        self.assertIsNone(card_targets({**task, "body": upper}, [])[1], "stamps are written lowercase")
        self.assertEqual(card_verdict("verify-diff", "done", []), "pass")
        self.assertEqual(card_verdict("verify-diff", "done", [{"outcome": "changes_requested"}]), "reject")
        meta = {"branch": "b", "head_sha": SHA64.upper()}
        self.assertEqual(local_target_from_metadata(meta)["head_sha"], SHA64)
        arena = "- Arena: `ar_abcdef` (role=`judge`, target=`holdout`, vendor=`x`, model=`m`)"
        self.assertEqual(parse_arena_tag(arena)["target"], None)

    def test_chunked_metrics_runs_query_over_many_cards(self):
        from factonio.metrics import compute_metrics

        with isolated_hermes_home(stores=True) as home:
            db = home / "big.db"
            conn = sqlite3.connect(db)
            conn.execute(
                "CREATE TABLE tasks (id TEXT, title TEXT, assignee TEXT, status TEXT, tenant TEXT, skills TEXT, "
                "created_at REAL, completed_at REAL, consecutive_failures INTEGER, result TEXT, body TEXT)"
            )
            conn.execute(
                "CREATE TABLE task_runs (id INTEGER PRIMARY KEY, task_id TEXT, started_at REAL, ended_at REAL, "
                "outcome TEXT, metadata TEXT)"
            )
            now = time.time()
            n = 1100
            conn.executemany(
                "INSERT INTO tasks VALUES (?, ?, 'factonio', 'done', 'ten', ?, ?, ?, 0, NULL, '')",
                [(f"t{i}", f"[implement] {i}", json.dumps(["factonio:implement"]), now - 100, now - 50) for i in range(n)],
            )
            conn.executemany(
                "INSERT INTO task_runs (task_id, started_at, ended_at, outcome, metadata) VALUES (?, ?, ?, 'completed', '{}')",
                [(f"t{i}", now - 90, now - 60) for i in range(n)] + [("t0", now - 59, now - 55)],
            )
            conn.commit()
            conn.close()
            result = compute_metrics(db, range_key="all", trail_db=home / "trail.db", now=now)
        self.assertEqual(result["phases"]["build"]["count"], n)
        self.assertEqual(result["rework"]["cards_with_rework"], 1)
        self.assertEqual(result["rework"]["avg_runs_per_build_card"], round((n + 1) / n, 2))


def _seed_board(db_path: Path, now: float, count: int) -> None:
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing(db_path=db_path) as conn:
        for i in range(count):
            tid = f"t_{i:04d}"
            status = "blocked" if i % 2 else "running"
            conn.execute(
                "INSERT INTO tasks (id, title, assignee, status, tenant, skills, created_at, started_at, "
                "consecutive_failures, worker_pid, result) VALUES (?, ?, 'factonio', ?, 'acme', ?, ?, ?, ?, ?, 'r')",
                (tid, f"[implement] {i}", status, json.dumps(["factonio:implement"]), now - 7200, now - 7200,
                 5 if status == "blocked" else 0, 4242),
            )
            run = conn.execute(
                "INSERT INTO task_runs (task_id, profile, status, started_at, worker_pid) "
                "VALUES (?, 'factonio', 'running', ?, 4242)",
                (tid, now - 7200),
            ).lastrowid
            conn.execute(
                "INSERT INTO task_events (task_id, run_id, kind, payload, created_at) VALUES (?, ?, 'heartbeat', NULL, ?)",
                (tid, run, now - 60),
            )
            for j in range(10):
                conn.execute(
                    "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, 'human', ?, ?)",
                    (tid, f"c{j}", now - 7000 + j),
                )
        conn.commit()


class TestWatchdogBatchedQueries(unittest.TestCase):
    def _scan_counting(self, db: Path, now: float) -> tuple[list[dict], int]:
        from factonio.foundation import store_kanban
        from factonio.runtime import watchdog

        statements: list[str] = []
        real_open = store_kanban.open_kanban_ro

        def traced(path, **kwargs):
            conn = real_open(path, **kwargs)
            if conn is not None:
                conn.set_trace_callback(statements.append)
            return conn

        with mock.patch.object(watchdog, "open_kanban_ro", traced):
            findings = watchdog.scan_stuck_cards(
                db, now=now, pid_alive_fn=lambda pid: False, runs_root=db.parent / "no-runs"
            )
        return findings, len([s for s in statements if s.lstrip().upper().startswith("SELECT")])

    def test_query_count_is_independent_of_card_count(self):
        now = time.time()
        with isolated_hermes_home(stores=True) as home:
            small, big = home / "small.db", home / "big.db"
            _seed_board(small, now, 4)
            _seed_board(big, now, 40)
            small_findings, small_queries = self._scan_counting(small, now)
            big_findings, big_queries = self._scan_counting(big, now)
        self.assertGreater(small_queries, 0, "the trace hook saw the scan's queries")
        self.assertEqual(small_queries, big_queries, "per-card N+1 queries are gone")
        self.assertEqual(len(big_findings), 40)
        kinds = {f["task_id"]: f["kind"] for f in big_findings}
        self.assertEqual(kinds["t_0000"], "dead_worker")
        self.assertEqual(kinds["t_0001"], "retry_cap_reached")
        self.assertEqual({f["run_id"] is not None for f in big_findings}, {True})

    def test_batched_comments_keep_newest_first_window(self):
        from factonio.runtime import watchdog

        now = time.time()
        with isolated_hermes_home(stores=True) as home:
            db = home / "k.db"
            _seed_board(db, now, 2)
            conn = watchdog.open_kanban_ro(db)
            assert conn is not None
            with conn:
                activity = watchdog._batched_card_activity(
                    conn, ["t_0000", "t_0001"], running_ids=["t_0000"],
                    comment_cols=watchdog.table_columns(conn, "task_comments"),
                    run_select="id, status", event_cols=watchdog.table_columns(conn, "task_events"),
                )
            conn.close()
        self.assertEqual([c["body"] for c in activity["comments"]["t_0000"]], [f"c{j}" for j in range(9, 1, -1)])
        self.assertEqual(set(activity["runs"]), {"t_0000", "t_0001"})
        self.assertNotIn("task_id_", activity["runs"]["t_0000"])
        self.assertIsNone(activity["event_ts"].get("t_0000"), "heartbeats are not progress")
        self.assertNotIn("t_0001", activity["progress_event_ts"])
        self.assertAlmostEqual(activity["last_event"]["t_0001"], now - 60, places=3)


class TestValidatorBarrierDiagnostics(unittest.TestCase):
    def test_rejected_inputs_never_echo_holdout_references_in_value_error(self):
        from factonio.foundation import validators
        from factonio.foundation.vocabulary import contains_holdout_reference

        tainted = (
            "holdout/private",
            "hol\tdout/private",
            "hol\x00dout/private",
            b"hol\tdout/private",
            ["hol\tdout/s1.md"],
            {"k": "hol\x00dout/x"},
            {"hol\tdout/x": 1},
            [[[[[[[[["deep"]]]]]]]]],
        )
        for bad in tainted:
            for fn in (validators.validate_full_sha, validators.validate_pr_number, validators.validate_retry_limit):
                with self.subTest(fn=fn.__name__, bad=bad), self.assertRaises(ValueError) as ctx:
                    fn(bad)
                self.assertIn("<redacted>", str(ctx.exception))
                self.assertFalse(contains_holdout_reference(str(ctx.exception)), str(ctx.exception))
        for bad_branch in ("-holdout/x", "a..holdout", "holdout bad", "hold\tout/x", "hol\x00dout/x", ["hold\tout/x"]):
            with self.subTest(branch=bad_branch), self.assertRaises(ValueError) as ctx:
                validators.validate_default_branch(bad_branch)
            self.assertIn("<redacted>", str(ctx.exception))
            self.assertFalse(contains_holdout_reference(str(ctx.exception)), str(ctx.exception))
        # Non-sensitive diagnostics keep their exact repr.
        with self.assertRaises(ValueError) as ctx:
            validators.validate_retry_limit("abc")
        self.assertIn("'abc'", str(ctx.exception))


class TestNamedRowId(unittest.TestCase):
    def test_a_written_row_takes_the_named_id_and_a_malformed_id_writes_nothing(self):
        from factonio import trail

        with isolated_hermes_home():
            named = trail.new_decision_id()
            row, status = trail.log_decision_once("note", existing=lambda conn: None, why="named", row_id=named)
            self.assertEqual((row["id"], status), (named, "written"))
            for bad in ("", " d_0123456789ab", "d_0123456789AB", "d_0123456789a", "d_0123456789ab\x00", 7):
                with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "row_id must be a decision id"):
                    trail.log_decision_once("note", existing=lambda conn: None, row_id=bad)
            self.assertEqual([r["id"] for r in trail.query_decisions(limit=10)], [named])


class TestReportAndFormalPorts(unittest.TestCase):
    def test_report_threshold_key_direction_and_default(self):
        from factonio.foundation.ports import ReportThreshold

        self.assertEqual(ReportThreshold("min_mutation_score", "mutation_score", "min", 80).default, 80)
        self.assertIsNone(ReportThreshold("max_worst_crap", "worst_crap", "max").default)
        for args in (("max_x", "x", "upper"), ("min_x", "x", "max"), ("max_", "", "max"), ("max_x", "x", "max", -1),
                     ("max_x", "x", "max", float("nan")), ("max_x", "x", "max", True), ("max_x", "x", "max", "1")):
            with self.subTest(args=args), self.assertRaises(ValueError):
                ReportThreshold(*args)

    def test_report_summary_freezes_metrics_and_caps_findings(self):
        import dataclasses
        import operator

        from factonio.foundation.ports import MAX_REPORT_FINDINGS, ReportFinding, ReportSummary

        finding = ReportFinding("py/sql", "error", "tainted query", "app/db.py", 1)
        metrics = {"error_count": 1, "mutation_score": None}
        summary = ReportSummary("sarif", metrics, (finding,), 30)
        metrics["error_count"] = 9
        self.assertEqual(dict(summary.metrics), {"error_count": 1, "mutation_score": None})
        self.assertEqual(hash(summary), hash(ReportSummary("sarif", {}, (finding,), 30)))
        with self.assertRaises(TypeError):
            operator.setitem(summary.metrics, "x", 1)
        frozen_field = "finding_count"
        with self.assertRaises(dataclasses.FrozenInstanceError):
            setattr(summary, frozen_field, 1)
        self.assertEqual(len(ReportSummary("s", {}, (finding,) * MAX_REPORT_FINDINGS, 20).findings), 20)
        for args in (("", {}, (), 0), ("s", [], (), 0), ("s", {"": 1}, (), 0), ("s", {"m": -1}, (), 0),
                     ("s", {"m": float("inf")}, (), 0), ("s", {"m": False}, (), 0), ("s", {}, [finding], 1),
                     ("s", {}, ("x",), 1), ("s", {}, (finding,) * 21, 21), ("s", {}, (finding,), 0),
                     ("s", {}, (), -1), ("s", {}, (), True), ("s", {}, (), 1.0)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                ReportSummary(*args)
        for args in ((1, "error", "m"), ("r", "error", "m", 3), ("r", "e", "m", None, 0), ("r", "e", "m", "p", True)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                ReportFinding(*args)

    def test_report_summary_line_coverage_is_a_trailing_optional_read_only_mapping(self):
        import dataclasses
        import operator

        from factonio.foundation.ports import FileLineCoverage, ReportSummary

        self.assertEqual([f.name for f in dataclasses.fields(ReportSummary)],
                         ["parser", "metrics", "findings", "finding_count", "line_coverage", "attribute_presence",
                          "event_presence", "findings_digest", "journey_evidence"])
        self.assertIsNone(ReportSummary("sarif", {}, (), 0).line_coverage)
        lines = FileLineCoverage(frozenset({1, 3}), frozenset({2}))
        summary = ReportSummary("lcov", {"line_coverage": 50.0}, (), 0, {"src/a.py": lines})
        self.assertEqual(summary.line_coverage, {"src/a.py": lines})
        self.assertEqual(summary, ReportSummary("lcov", {"line_coverage": 50.0}, (), 0, {"src/a.py": lines}))
        self.assertNotEqual(summary, ReportSummary("lcov", {"line_coverage": 50.0}, (), 0, {"src/b.py": lines}))
        self.assertEqual(hash(summary), hash(ReportSummary("lcov", {}, (), 0)))
        with self.assertRaises(TypeError):
            operator.setitem(summary.line_coverage, "x", lines)
        with self.assertRaisesRegex(ValueError, "disjoint"):
            FileLineCoverage(frozenset({2}), frozenset({2}))

    def test_report_config_is_canonical_and_immutable(self):
        from factonio.foundation.ports import ReportConfig

        config = ReportConfig("mutation_v2", "reports/m.json", {"min_mutation_score": 80.0, "max_pending_count": None})
        self.assertEqual(list(config.to_dict()), ["parser", "path", "thresholds"])
        self.assertEqual(list(config.to_dict()["thresholds"]), ["max_pending_count", "min_mutation_score"])
        self.assertIsNot(config.to_dict()["thresholds"], config.to_dict()["thresholds"])
        self.assertEqual(ReportConfig("p", "r.json").to_dict(), {"parser": "p", "path": "r.json", "thresholds": {}})
        self.assertEqual(hash(ReportConfig("p", "r.json")), hash(ReportConfig("p", "r.json", {"x": 1})))
        for args in (("", "r.json"), ("p", ""), ("p", None), ("p", "r.json", {"x": -0.5}), ("p", "r.json", None)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                ReportConfig(*args)

    def test_formal_config_request_step_and_result_invariants(self):
        import operator

        from factonio.foundation.ports import FormalBackendConfig, FormalStep, FormalVerifyRequest, FormalVerifyResult

        config = FormalBackendConfig("tlc", {"init": "Init", "invariants": ("Safe",)})
        self.assertEqual(config.to_dict(), {"backend": "tlc", "init": "Init", "invariants": ["Safe"]})
        for args in (("",), ("tlc", {"backend": "tlc"}), ("tlc", [])):
            with self.subTest(args=args), self.assertRaises(ValueError):
                FormalBackendConfig(*args)
        req = FormalVerifyRequest(config, {"M.tla": "---- MODULE M ----"}, "{}\n", True, False, 30, {"PATH": "/bin"})
        with self.assertRaises(TypeError):
            operator.setitem(req.sources, "x.tla", "")
        self.assertIsNone(FormalVerifyRequest(config, {}, None, False, False, 0.5).env)
        self.assertIsInstance(hash(req), int)
        for changes in ({"config": config.to_dict()}, {"sources": {"../M.tla": ""}}, {"sources": {"a/M.tla": ""}},
                        {"sources": {"..": ""}}, {"sources": {"M.tla": 1}}, {"sources": {"M.tla": "\0"}},
                        {"trace_text": b"{}"}, {"model_check": 1}, {"syntax_check": None}, {"timeout": 0},
                        {"timeout": float("inf")}, {"timeout": True}, {"env": {"A=B": "1"}}, {"env": {"": "1"}},
                        {"env": {"A": None}}, {"env": []}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                FormalVerifyRequest(**{**vars(req), **changes})
        ok = FormalStep("sany", 0, True, False, False, "", "")
        for args in (("x", 1, True, False, False, "", ""), ("x", 0, True, True, False, "", ""),
                     ("x", 0, True, False, True, "", ""), ("x", None, True, False, False, "", ""),
                     ("", 0, False, False, False, "", ""), ("x", 0, 1, False, False, "", ""),
                     ("x", "0", False, False, False, "", ""), ("x", 0, False, False, False, None, "")):
            with self.subTest(args=args), self.assertRaises(ValueError):
                FormalStep(*args)
        result = FormalVerifyResult(True, "tlc", "tlc", (ok,), True, None, 1, 3, (), False)
        self.assertEqual(result.steps, (ok,))
        bad = FormalStep("tlc", 12, False, False, False, "", "invariant violated")
        for changes in ({"unrunnable": True}, {"errors": ("x",)}, {"model_check_ok": False}, {"trace_ok": False},
                        {"steps": (ok, bad)}, {"steps": [ok]}, {"errors": [1]}, {"trace_count": -1},
                        {"record_count": True}, {"trace_ok": 1}, {"backend": ""}, {"engine": None}, {"ok": None}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                FormalVerifyResult(**{**vars(result), **changes})
        self.assertFalse(FormalVerifyResult(False, "tlc", "tlc", (bad,), False, None, 0, 0, ("x",), True).ok)
        failed = FormalVerifyResult(False, "tlc", "tlc", (ok, bad), False, None, 0, 0, (), False)
        self.assertFalse(failed.unrunnable)
        self.assertTrue(FormalVerifyResult(False, "tlc", "tlc", (), None, None, 0, 0, ("no java",), True).unrunnable)
        for step in (FormalStep("tlc", None, False, True, False, "", ""), FormalStep("tlc", 127, False, False, True, "", "")):
            self.assertTrue(FormalVerifyResult(**{**vars(failed), "steps": (ok, step), "unrunnable": True}).unrunnable)
            with self.subTest(step=step), self.assertRaisesRegex(ValueError, "timed-out or unrunnable step"):
                FormalVerifyResult(**{**vars(failed), "steps": (ok, step)})

    def test_formal_config_options_are_deep_frozen_and_detached(self):
        import operator

        from factonio.foundation.ports import EnvRunnerConfig, FormalBackendConfig

        invariants, actions = ["Safe"], {"init": {"vars": ["x"]}}
        config = FormalBackendConfig("tlc", {"invariants": invariants, "event_actions": actions, "t": (["a"],)})
        expected = {"backend": "tlc", "invariants": ["Safe"], "event_actions": {"init": {"vars": ["x"]}}, "t": [["a"]]}
        invariants.clear()
        actions["init"]["vars"].append("y")
        actions["boot"] = {}
        self.assertEqual(config.to_dict(), expected)
        self.assertEqual(config.options["invariants"], ("Safe",))
        self.assertEqual(config.options["t"], (("a",),))
        nested = config.options["event_actions"]
        for mutate in (lambda: operator.setitem(nested, "boot", {}), lambda: operator.setitem(nested["init"], "v", 1),
                       lambda: config.options["invariants"].append("x"), lambda: nested["init"]["vars"].append("y"),
                       lambda: operator.setitem(config.options["t"][0], 0, "b")):
            with self.assertRaises((TypeError, AttributeError)):
                mutate()
        thawed = config.to_dict()
        thawed["invariants"].append("Live")
        thawed["event_actions"]["init"]["vars"].clear()
        thawed["t"][0].append("b")
        self.assertEqual(config.to_dict(), expected)
        self.assertEqual(config, FormalBackendConfig("tlc", {k: v for k, v in expected.items() if k != "backend"}))
        shallow = ["a"]
        runtime = EnvRunnerConfig("host", {"a": shallow})
        self.assertIs(runtime.options["a"], shallow)

    def test_formal_config_options_nesting_is_bounded(self):
        from factonio.foundation.ports import _MAX_OPTION_DEPTH, FormalBackendConfig

        def nest(levels, leaf):
            value = leaf
            for i in range(levels):
                value = {"k": value} if i % 2 else [value]
            return value

        legit = FormalBackendConfig("tlc", {"o": nest(4, "x")})
        self.assertEqual(legit.to_dict(), {"backend": "tlc", "o": nest(4, "x")})
        edge = {"o": nest(_MAX_OPTION_DEPTH - 1, "x")}
        self.assertEqual(FormalBackendConfig("tlc", edge).to_dict(), {"backend": "tlc", **edge})
        for levels in (_MAX_OPTION_DEPTH, 5000):
            with self.assertRaisesRegex(ValueError, "maximum nesting depth"):
                FormalBackendConfig("tlc", {"o": nest(levels, "x")})

    def test_ports_conform_and_registries_are_wired_through_the_adapters_package(self):
        from factonio import adapters
        from factonio.foundation import ports, registries

        self.assertEqual((registries.REPORT_PARSER_REGISTRY.kind, registries.FORMAL_BACKEND_REGISTRY.kind),
                         ("report_parser", "formal_backend"))
        self.assertIs(registries.REPORT_PARSER_REGISTRY.id_re, registries.STACK_PACK_ID_RE)
        before = (registries.REPORT_PARSER_REGISTRY.items(), registries.FORMAL_BACKEND_REGISTRY.items())
        with mock.patch.object(adapters, "register_builtin_report_parsers") as reports, \
                mock.patch.object(adapters, "register_builtin_formal_backends") as formal:
            adapters.register_builtin_adapters()
        reports.assert_called_once_with()
        formal.assert_called_once_with()
        adapters.register_builtin_adapters()
        self.assertEqual((registries.REPORT_PARSER_REGISTRY.items(), registries.FORMAL_BACKEND_REGISTRY.items()), before)
        self.assertTrue(issubclass(ports.ReportParseError, ValueError))
        self.assertTrue(issubclass(ports.FormalBackendError, RuntimeError))
        self.assertNotIsInstance(object(), ports.ReportParser)
        self.assertNotIsInstance(object(), ports.FormalBackend)

    def test_bare_python_s_imports_and_registers_every_adapter(self):
        code = ("import sys, types, importlib; pkg = types.ModuleType('_fa'); pkg.__path__ = [sys.argv[1]]; "
                "sys.modules['_fa'] = pkg; a = importlib.import_module('_fa.adapters'); a.register_builtin_adapters(); "
                "r = importlib.import_module('_fa.foundation.registries'); print(len(r.ENV_RUNNER_REGISTRY.ids()))")
        proc = subprocess.run([sys.executable, "-S", "-I", "-c", code, str(PLUGIN_ROOT / "src" / "factonio")], capture_output=True,
                              text=True, timeout=60, check=False)
        self.assertEqual((proc.returncode, proc.stdout.strip()), (0, "3"), proc.stderr)


class TestPlatformSupport(unittest.TestCase):
    def test_posix_support_error_accepts_only_non_win32_posix_hosts(self):
        from factonio.foundation.platform_support import posix_support_error

        for os_name, platform in (("posix", "linux"), ("posix", "darwin")):
            self.assertIsNone(posix_support_error(os_name, platform))
        for os_name, platform in (("nt", "win32"), ("posix", "win32"), ("nt", "cygwin"), ("java", "linux")):
            msg = posix_support_error(os_name, platform)
            assert msg is not None
            self.assertNotIn("\n", msg)
            self.assertNotRegex(msg, r"/(home|Users|root)/|HERMES_HOME|\.hermes")
            for phrase in ("POSIX", "Linux", "macOS", "WSL2", "Linux filesystem", "/mnt/c/",
                           "Native Windows is not supported", f"os.name={os_name!r}, sys.platform={platform!r}"):
                self.assertIn(phrase, msg)


if __name__ == "__main__":
    unittest.main()
