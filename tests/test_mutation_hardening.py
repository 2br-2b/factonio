"""Fast, hermetic boundary tests for the pure core: mutation-core reruns this module for every mutant."""

from __future__ import annotations

import json
import re
import sqlite3
import sys
import unittest
from pathlib import Path
from typing import Any, Optional

from tests._env import PLUGIN_ROOT, init_trail_store, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

# Port, cold-read fast-path, specialist stamp and Unit Retry suites: the `mutation-core` manifest runs only this module, so it re-exports them.
from tests.test_glossary_read_compat import TestUnitRetries as TestUnitRetries
from tests.test_mutation_hardening_cold_read import TestColdReadFastPathHardening as TestColdReadFastPathHardening
from tests.test_foundation_layer import TestNamedRowId as TestNamedRowId, TestReportAndFormalPorts as TestReportAndFormalPorts, TestVocabulary as TestVocabulary
from tests.test_formal_backend_contracts import TestValidateFormalConfig as TestValidateFormalConfig
from tests.test_report_parser_contracts import TestValidateReportConfig as TestValidateReportConfig, TestValidateReportParser as TestValidateReportParser
from tests.test_specialist_reviewers import TestCardIdentity as TestCardIdentity
from tests.test_harness_schema_v4_core import TestVocabularyV4 as TestVocabularyV4

SHA = "a" * 40
SHA2 = "b" * 40


class TestValidatorsHardening(unittest.TestCase):
    def test_json_duplicate_keys(self):
        from factonio.foundation.validators import no_duplicate_keys
        self.assertEqual(json.loads('{"a":1}', object_pairs_hook=no_duplicate_keys), {"a": 1})
        with self.assertRaises(ValueError):
            json.loads('{"a":1,"a":1}', object_pairs_hook=no_duplicate_keys)

    def test_normalize_repo(self):
        from factonio.foundation.validators import normalize_repo

        self.assertEqual(normalize_repo("Acme/Svc"), ("Acme/Svc", "acme-svc"))
        self.assertEqual(normalize_repo("https://github.com/a/b.git"), ("a/b", "a-b"))
        self.assertEqual(normalize_repo("git@github.com:o/r"), ("o/r", "o-r"))
        for bad in (None, "", "nope", "a/b/c", "  https://github.com/a/b.git  ", " a/b", "a/b "):
            with self.assertRaises(ValueError):
                normalize_repo(bad)  # type: ignore[arg-type]

    def test_workstreams_and_dirnames(self):
        from factonio.foundation.validators import make_workstream, safe_workstream_dirname

        self.assertEqual(make_workstream("Acme-Svc", issue_number=7), "acme-svc-i7")
        self.assertEqual(make_workstream("acme", label="Fix Bug!"), "acme-fix-bug")
        self.assertRegex(make_workstream("acme", label="!!!"), r"^acme-\d+$")
        self.assertEqual(safe_workstream_dirname(None), "default")
        self.assertEqual(safe_workstream_dirname(""), "default")
        self.assertEqual(safe_workstream_dirname("---"), "default")
        self.assertEqual(safe_workstream_dirname("My Workstream"), "my-workstream")

    def test_single_line_and_stamp_token(self):
        from factonio.foundation.validators import single_line, stamp_token

        self.assertEqual(single_line("a\nb\t c\x00d"), "a b c d")
        self.assertEqual(single_line(None), "")
        self.assertEqual(stamp_token("x`y", "dflt"), "x'y")
        self.assertEqual(stamp_token("", "dflt"), "dflt")
        self.assertEqual(stamp_token(None, "dflt"), "dflt")
        self.assertEqual(stamp_token("  ", "dflt"), "dflt")

    def test_require_clean_str(self):
        from factonio.foundation.validators import require_clean_str

        self.assertIsNone(require_clean_str(None, "f", optional=True))
        self.assertIsNone(require_clean_str("ok", "f", non_empty=True))
        self.assertIsNone(require_clean_str("", "f"))
        with self.assertRaisesRegex(ValueError, "f must be a string; got NoneType"):
            require_clean_str(None, "f")
        with self.assertRaisesRegex(ValueError, "must be a string; got int"):
            require_clean_str(1, "f", optional=True)
        with self.assertRaisesRegex(ValueError, "not valid UTF-8"):
            require_clean_str("\ud800", "f")
        with self.assertRaisesRegex(ValueError, "NUL"):
            require_clean_str("a\x00", "f")
        with self.assertRaisesRegex(ValueError, "non-empty"):
            require_clean_str("  ", "f", non_empty=True)

    def test_shas(self):
        from factonio.foundation.validators import is_full_sha, validate_full_sha

        self.assertTrue(is_full_sha("A" * 40))
        self.assertTrue(is_full_sha("b" * 64))
        for bad in ("a" * 39, "a" * 41, " " + "a" * 40, "g" * 40, None, 40):
            self.assertFalse(is_full_sha(bad), bad)
        self.assertEqual(validate_full_sha("A" * 40), "a" * 40)
        with self.assertRaises(ValueError):
            validate_full_sha(" " + "A" * 40 + "\n")
        with self.assertRaisesRegex(ValueError, "^sha must be a full"):
            validate_full_sha("abc", "sha")
        with self.assertRaises(ValueError):
            validate_full_sha(None)

    def test_pr_number_boundaries(self):
        from factonio.foundation.validators import validate_pr_number

        self.assertEqual(validate_pr_number(1), 1)
        self.assertEqual(validate_pr_number("12"), 12)
        self.assertEqual(validate_pr_number(3.0), 3)
        for bad in (0, -1, True, False, 2.5, "x", None, "0"):
            with self.assertRaises(ValueError, msg=bad):
                validate_pr_number(bad)
        with self.assertRaisesRegex(ValueError, "^num must be"):
            validate_pr_number(0, "num")

    def test_default_branch(self):
        from factonio.foundation.validators import validate_branch_field, validate_default_branch

        self.assertEqual(validate_default_branch("feature/x.y"), "feature/x.y")
        for bad, why in ((None, "non-empty"), ("", "non-empty"), ("  ", "whitespace"), ("-x", "start with"),
                         (" main", "whitespace"), ("main ", "whitespace"), ("\u00a0main", "whitespace"),
                         ("main\u2000", "whitespace"), (" -x", "whitespace"), (" +x", "whitespace"),
                         ("a..b", "'..'"), ("a b", "whitespace"), ("a\x01b", "control"), ("a\x7fb", "control"),
                         ("a\x1bb", "control")):
            with self.assertRaisesRegex(ValueError, why, msg=repr(bad)):
                validate_default_branch(bad)
        self.assertEqual(validate_default_branch("a\x20b".replace(" ", "~")), "a~b")
        with self.assertRaisesRegex(ValueError, "^base_branch must not start"):
            validate_branch_field("-x", "base_branch")
        self.assertEqual(validate_branch_field("dev", "base_branch"), "dev")

    def test_default_branch_refuses_refspecs_and_trailing_controls(self):
        from factonio.foundation.validators import validate_default_branch

        for bad, why in (("main:evil", "':'"), ("+main", "start with"), ("+", "start with"), ("a..", "'..'"),
                         ("main\n", "control"), ("main\r", "control"), (" main\t", "control"),
                         ("ma\x85in", "control"), ("ma\x9fin", "control"), ("ma\u2028in", "control"),
                         ("ma\u2029in", "control"), ("ma\u3000in", "whitespace")):
            with self.assertRaisesRegex(ValueError, why, msg=repr(bad)):
                validate_default_branch(bad)
        self.assertEqual(validate_default_branch("re+lease/a-b"), "re+lease/a-b")

    def test_anchored_identifier_regexes_refuse_trailing_newlines(self):
        from factonio.foundation import validators as v

        for rx, good in ((v.ARENA_ID_RE, "ar_abcdef"), (v.UNIT_SLUG_RE, "a-1"), (v.OWNER_REPO_RE, "a/b")):
            self.assertTrue(rx.match(good), rx.pattern)
            for bad in (good + "\n", "\n" + good, good + "\nx"):
                self.assertIsNone(rx.match(bad), (rx.pattern, bad))
        self.assertFalse(v.is_local_repo_name("local/x\n"))

    def test_normalize_repo_refuses_dot_dash_and_empty_segments(self):
        from factonio.foundation.validators import normalize_repo, parse_repo_spec

        self.assertEqual(normalize_repo("https://github.com/a-b/c.d.git"), ("a-b/c.d", "a-b-c-d"))
        self.assertEqual(normalize_repo("a/b-"), ("a/b-", "a-b"))
        for bad in ("../b", "a/..", "./b", "a/.", "-a/b", "a/-b", "https://github.com/-a/b", "git@github.com:a/-b",
                    "_/_", "a/b\n", "a/b/c", "", "a"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                normalize_repo(bad)
        with self.assertRaisesRegex(ValueError, "no letters or digits"):
            normalize_repo("_/.-")
        for bad in ("https://h.io/-a/b", "https://h.io/a/-b", "ssh://git@h.io/_/_", "https://h.io/a/b\n"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                parse_repo_spec(bad)
        self.assertEqual(parse_repo_spec("https://h.io/a-/b_"), ("a-/b_", "a--b", "h.io"))

    def test_git_ref_name(self):
        from factonio.foundation.validators import validate_git_ref_name

        class Proc:
            def __init__(self, code: int):
                self.returncode = code

        calls: list[list[str]] = []

        def ok(args: list[str], *, cwd: Path) -> Proc:
            calls.append(args)
            return Proc(0)

        self.assertIsNone(validate_git_ref_name(Path("."), "main", "b", run_git=ok))
        self.assertEqual(calls, [["check-ref-format", "refs/heads/main"], ["check-ref-format", "--branch", "main"]])
        for name in ("@", "HEAD"):
            with self.assertRaisesRegex(ValueError, f"b '{name}' is not a valid branch name"):
                validate_git_ref_name(Path("."), name, "b", run_git=ok)
        with self.assertRaises(ValueError):
            validate_git_ref_name(Path("."), "x", "b", run_git=lambda args, cwd: Proc(1))

    def test_workstream_slug(self):
        from factonio.foundation.validators import validate_workstream_slug

        self.assertEqual(validate_workstream_slug("acme.svc_1-x"), "acme.svc_1-x")
        for bad in (None, "", "-x", "a/b", "a..b", "x" * 129, "my-holdout-run", 5):
            with self.assertRaises(ValueError, msg=bad):
                validate_workstream_slug(bad)
        self.assertEqual(validate_workstream_slug("a" * 128), "a" * 128)

    def test_retry_limit(self):
        from factonio.foundation.validators import validate_retry_limit

        self.assertEqual(validate_retry_limit(1), 1)
        self.assertEqual(validate_retry_limit(7, "max_retries"), 7)
        for bad in (0, -1, True, False, None, 1.0, "3", [3]):
            with self.assertRaisesRegex(ValueError, rf"^max_retries must be an integer >= 1; got {re.escape(repr(bad))}$", msg=bad):
                validate_retry_limit(bad, "max_retries")
        with self.assertRaisesRegex(ValueError, r"^max_retries must be"):
            validate_retry_limit(0)

    def test_model_phase_selector(self):
        from factonio.foundation.validators import MODEL_PHASE_SELECTORS, resolve_model_phase_selector

        expected = {
            "define": ("define", None), "design": ("design", None), "build": ("build", None),
            "implement": ("build", None), "verify": ("verify", None), "verify-code": ("verify", "verify-code"),
            "verify-diff": ("verify", "verify-code"), "verify-behavior": ("verify", "verify-behavior"),
            "verify-blackbox": ("verify", "verify-behavior"), "watchdog": ("watchdog", None),
            "summary": ("summary", None),
        }
        self.assertEqual(MODEL_PHASE_SELECTORS, expected)
        self.assertEqual(list(MODEL_PHASE_SELECTORS), list(expected))
        self.assertEqual(resolve_model_phase_selector("  Build "), ("build", None))
        self.assertEqual(resolve_model_phase_selector("VERIFY-CODE"), ("verify", "verify-code"))
        for bad in ("", "gate", "verify-formal", "implementation", None, 3):
            with self.assertRaisesRegex(ValueError, rf"^Unknown phase {re.escape(repr(bad))} \(expected one of define, design, build, "
                                        r"implement, verify, verify-code, verify-diff, verify-behavior, "
                                        r"verify-blackbox, watchdog, summary\)$", msg=bad):
                resolve_model_phase_selector(bad)


class TestIdempotencyValidatorsHardening(unittest.TestCase):
    def test_validate_idempotency_key_boundaries_and_messages(self):
        from factonio.foundation.validators import IDEMPOTENCY_KEY_MAX_LEN, validate_idempotency_key

        self.assertEqual(IDEMPOTENCY_KEY_MAX_LEN, 128)
        for good in ("k", "x" * 128, "a.b_c-d:e/f"):
            self.assertIs(validate_idempotency_key(good), good)
        cases = (
            (None, "idempotency_key must be a string; got NoneType"),
            ("\ud800", "idempotency_key is not valid UTF-8"),
            ("a\x00", "idempotency_key must not contain NUL"),
            ("", "idempotency_key must be 1-128 characters long"),
            ("x" * 129, "idempotency_key must be 1-128 characters long"),
            ("k\x7f", "idempotency_key must not contain whitespace or control characters"),
            ("a b", "idempotency_key must not contain whitespace or control characters"),
            ("\u00a0", "idempotency_key must not contain whitespace or control characters"),
            ("HOLDOUT", "idempotency_key must not contain Information Barrier references"),
        )
        for value, message in cases:
            with self.subTest(value=value), self.assertRaises(ValueError) as caught:
                validate_idempotency_key(value)
            self.assertTrue(str(caught.exception).startswith(message), str(caught.exception))
        with self.assertRaisesRegex(ValueError, "^hdr must be 1-128"):
            validate_idempotency_key("", "hdr")

    def test_decision_request_fingerprint_pins_the_canonical_json(self):
        import hashlib

        from factonio.foundation.validators import decision_request_fingerprint

        def digest(text: str) -> str:
            return hashlib.sha256(text.encode("utf-8")).hexdigest()

        empty = ('{"actor":"","card_id":"","decision":"note","evidence":{},"phase":"","repo_slug":"","result":"",'
                 '"supersedes_id":"","why":"","workstream":""}')
        self.assertEqual(decision_request_fingerprint(decision="note"), digest(empty))
        self.assertEqual(decision_request_fingerprint(decision=" note\n", evidence=None), digest(empty))
        names = ("actor", "phase", "why", "workstream", "repo_slug", "card_id", "result", "supersedes_id")
        full = decision_request_fingerprint(decision="d", evidence={"z": 1, "a": "é"}, **{n: f" {n} " for n in names})
        self.assertEqual(full, digest(
            '{"actor":"actor","card_id":"card_id","decision":"d","evidence":{"a":"\\u00e9","z":1},"phase":"phase",'
            '"repo_slug":"repo_slug","result":"result","supersedes_id":"supersedes_id","why":"why",'
            '"workstream":"workstream"}'
        ))
        self.assertEqual(decision_request_fingerprint(decision="d", phase=0), decision_request_fingerprint(
            decision="d", phase="0"))
        for bad in ({"x": float("inf")}, {"x": object()}):
            with self.subTest(bad=bad), self.assertRaises((TypeError, ValueError)):
                decision_request_fingerprint(decision="d", evidence=bad)


class TestForgeIdentityHardening(unittest.TestCase):
    def test_validate_github_host_boundaries(self):
        from factonio.foundation.validators import validate_github_host

        exact = ("a" * 61 + ".") * 4 + "b"  # 4 * 62 + 1 = 249 chars
        limit = exact + ".cde"  # 253 chars: the RFC-1123 maximum
        self.assertEqual(len(limit), 253)
        self.assertEqual(validate_github_host(limit), limit)
        self.assertEqual(validate_github_host("a.b"), "a.b")
        self.assertEqual(validate_github_host("a" * 63 + ".io"), "a" * 63 + ".io")
        for bad in (limit + "f", "ab", "a" * 64 + ".io", "holdout.corp.io", 5):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "^host must be a lowercase hostname"):
                validate_github_host(bad)

    def test_parse_repo_spec_branches(self):
        from factonio.foundation.validators import parse_repo_spec

        self.assertEqual(parse_repo_spec("a/b"), ("a/b", "a-b", None))
        self.assertEqual(parse_repo_spec("a/b", host="h.io"), ("a/b", "a-b", "h.io"))
        self.assertEqual(parse_repo_spec("a/b", host="github.com"), ("a/b", "a-b", None))
        self.assertEqual(parse_repo_spec("https://h.io/A/B.git"), ("A/B", "a-b", "h.io"))
        self.assertEqual(parse_repo_spec("https://h.io/a/b", host="h.io"), ("a/b", "a-b", "h.io"))
        self.assertEqual(parse_repo_spec("git@github.com:a/b"), ("a/b", "a-b", None))
        with self.assertRaisesRegex(ValueError, "conflicts with the repository URL host 'h.io'"):
            parse_repo_spec("https://h.io/a/b", host="x.io")
        for spec in ("./b", "a/.", "https://h.io/../b", "https://h.io/a/.."):
            with self.subTest(spec=spec), self.assertRaisesRegex(ValueError, "are not repository names"):
                parse_repo_spec(spec)
        with self.assertRaises(ValueError):
            parse_repo_spec("https://H\u212a.io/a/b")  # non-ASCII hosts are never case-folded into ASCII

    def test_local_names(self):
        from factonio.foundation.validators import derive_local_repo_name, is_local_repo_name

        self.assertTrue(is_local_repo_name("local/x"))
        self.assertFalse(is_local_repo_name("other/x"))
        self.assertFalse(is_local_repo_name("local"))
        self.assertFalse(is_local_repo_name(None))
        for bad in ("local/..", "local/.", "local/---", "local/_.-"):
            with self.subTest(bad=bad):
                self.assertFalse(is_local_repo_name(bad))
        self.assertTrue(is_local_repo_name("local/-a-"))
        self.assertTrue(is_local_repo_name("local/.9"))
        self.assertEqual(derive_local_repo_name("x"), ("local/x", "local-x"))
        self.assertEqual(derive_local_repo_name("-a b-"), ("local/a-b", "local-a-b"))
        for bad in ("", "-", "_", "my-holdout"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "cannot derive a local repository name"):
                derive_local_repo_name(bad)

    def test_local_only_entry(self):
        from factonio.foundation.validators import is_local_only_entry

        self.assertTrue(is_local_only_entry({"local_only": True}))
        self.assertTrue(is_local_only_entry({"repo": "LOCAL/x", "local_only": False}))
        for repo in ("local/..", "local/.", " Local/--- "):  # invalid names still never reach gh
            with self.subTest(repo=repo):
                self.assertTrue(is_local_only_entry({"repo": repo}))
        for entry in (None, ["local/x"], {}, {"local_only": 1, "repo": "a/x"}, {"repo": "a/local"}, {"repo": "local"},
                      {"repo": "localx/a"}, {"repo": "xlocal/a"}, {"repo": 7}):
            with self.subTest(entry=entry):
                self.assertFalse(is_local_only_entry(entry))

    def test_network_remote_url(self):
        from factonio.foundation.validators import is_network_remote_url

        for url in ("https://h.io/a/b", "HTTP://h.io/a", "ssh://git@h.io/a", "git://h.io/a", "git+ssh://h/a",
                    " git@h.io:a/b ", "h.io:a/b", "ext::sh -c x", "a:"):
            with self.subTest(url=url):
                self.assertTrue(is_network_remote_url(url))
        for url in ("/srv/a.git", "../a.git", "./h:a", "a/b:c", "file:///srv/a.git", "FILE:///a", ":a", "a.git",
                    "", None, 7):
            with self.subTest(url=url):
                self.assertFalse(is_network_remote_url(url))


class TestForgePortHardening(unittest.TestCase):
    def test_forge_host_boundaries(self):
        from factonio.foundation.validators import validate_forge_host

        exact = ("a" * 61 + ".") * 4 + "b" + ".cde"  # 253 chars
        for good in (exact, exact + ":65535", "a.b:1", "a.b:9", "a.b:10000", "a" * 63 + ".io"):
            self.assertEqual(validate_forge_host(good), good)
        for bad in (exact + "f", exact + "f:1", "ab", "ab:1", "a.b:65536", "a.b:99999", "a.b:0", "a.b:123456",
                    "a.b:", "a.b:x", ":1", "a" * 64 + ".io", "holdout.corp.io:1", 5, None):
            with self.subTest(bad=bad), self.assertRaisesRegex(
                ValueError, r"^host must be a lowercase hostname with an optional :port such as "
                            r"'gitlab.example.com:8443'; got "):
                validate_forge_host(bad)
        with self.assertRaisesRegex(ValueError, "^repos.host must"):
            validate_forge_host("x", "repos.host")

    def test_repo_path_boundaries(self):
        from factonio.foundation.validators import validate_repo_path

        self.assertEqual(validate_repo_path("a/b"), "a/b")
        self.assertEqual(validate_repo_path("a/b", max_segments=2), "a/b")
        self.assertEqual(validate_repo_path("a/b/c/d/e/f"), "a/b/c/d/e/f")
        for bad, kw in (("a", {}), ("a/b/c", {"max_segments": 2}), ("", {}), (None, {}), ("a/b c", {}),
                        ("a/", {}), ("/a", {})):
            with self.subTest(bad=bad), self.assertRaisesRegex(
                ValueError, r"^repo must be a 'group/\.\.\./repo' path of \[A-Za-z0-9_.-\] segments; got "):
                validate_repo_path(bad, **kw)
        for bad in ("a/.", "../b", "a/-b", "-a/b/c"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "are not repository names$"):
                validate_repo_path(bad)
        with self.assertRaisesRegex(ValueError, "^slug must not contain Information Barrier references$"):
            validate_repo_path("a/my-holdout", field="slug")
        self.assertEqual(validate_repo_path("a/x-.y_"), "a/x-.y_")

    def test_parse_forge_repo_spec_branches(self):
        from factonio.foundation.validators import parse_forge_repo_spec

        gl = {"default_host": "gitlab.com"}
        self.assertEqual(parse_forge_repo_spec("a/b", **gl), ("a/b", "a-b", None))
        self.assertEqual(parse_forge_repo_spec("a/b.git", **gl), ("a/b", "a-b", None))
        self.assertEqual(parse_forge_repo_spec("a/b", host="gitlab.com", **gl), ("a/b", "a-b", None))
        self.assertEqual(parse_forge_repo_spec("a/b", host="h.io:22", **gl), ("a/b", "a-b", "h.io:22"))
        self.assertEqual(parse_forge_repo_spec("http://H.io/a/b/", **gl), ("a/b", "a-b", "h.io"))
        self.assertEqual(parse_forge_repo_spec("git@h.io:a/b/c.git", host="h.io", **gl), ("a/b/c", "a-b-c", "h.io"))
        self.assertEqual(parse_forge_repo_spec("ssh://git@gitlab.com/a/b", **gl), ("a/b", "a-b", None))
        self.assertEqual(parse_forge_repo_spec("A_/B", default_host=None), ("A_/B", "a--b", None))  # == normalize_repo
        self.assertEqual(parse_forge_repo_spec("a/" + "b" * 80, **gl)[1], "a-" + "b" * 62)
        with self.assertRaisesRegex(ValueError, "^host 'x.io' conflicts with the repository URL host 'h.io'$"):
            parse_forge_repo_spec("https://h.io/a/b", host="x.io", **gl)
        with self.assertRaisesRegex(ValueError, "has no letters or digits for a slug$"):
            parse_forge_repo_spec("_/.-", **gl)
        for bad in ("a/b\n", "https://H\u212a.io/a/b", "https://h.io/a", "a/b/c", 7):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_forge_repo_spec(bad, max_segments=2, **gl)

    def test_change_id_boundaries(self):
        from factonio.foundation.validators import validate_change_id

        self.assertEqual(validate_change_id(1), 1)
        self.assertEqual(validate_change_id("1"), 1)
        self.assertEqual(validate_change_id("9999999999"), 9999999999)
        self.assertEqual(validate_change_id(9999999999), 9999999999)
        self.assertEqual(validate_change_id(2, forge="gitlab"), 2)
        for bad in (0, -1, False, True, 1.0, "0", "01", "99999999999", 10_000_000_000, "1 ", None):
            with self.subTest(bad=bad), self.assertRaisesRegex(
                ValueError, r"^change_id must be a positive integer on the github forge; got "):
                validate_change_id(bad)
        with self.assertRaisesRegex(ValueError, "^issue must be a positive integer on the gitlab forge"):
            validate_change_id("x", forge="gitlab", field="issue")
        self.assertEqual(validate_change_id("main", forge="local"), "main")
        self.assertEqual(validate_change_id("a/b", forge="local"), "a/b")
        self.assertEqual(validate_change_id("a.b/c.locked", forge="local"), "a.b/c.locked")
        for bad in ("HEAD", "@", "/main", "main/", "a//b", "/", "main~1", "@{-1}", "a.lock", ".a"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, f"^branch '{bad}' is not a valid local"):
                validate_change_id(bad, forge="local", field="branch")
        with self.assertRaisesRegex(ValueError, "^change_id 'x-holdout' is not a valid local branch name$"):
            validate_change_id("x-holdout", forge="local")
        with self.assertRaisesRegex(ValueError, "^branch must not contain"):
            validate_change_id("a b", forge="local", field="branch")
        with self.assertRaisesRegex(ValueError, "^unknown forge 'GitHub'$"):
            validate_change_id(1, forge="GitHub")

    def test_ports_validate_their_vocabularies(self):
        from factonio.foundation.ports import CHANGE_STATES, CHECK_STATUSES, ChangeCheck, ChangeState

        self.assertEqual(CHANGE_STATES, ("open", "merged", "closed"))
        self.assertEqual(CHECK_STATUSES, ("pass", "fail", "pending", "skipped"))
        for status in CHECK_STATUSES:
            self.assertEqual(ChangeCheck("c", status).status, status)
        with self.assertRaisesRegex(ValueError, "^check status must be one of pass, fail, pending, skipped; got 'ok'$"):
            ChangeCheck("c", "ok")
        state = ChangeState("github", 1, "open", SHA, "f", "main")
        self.assertTrue(state.is_open)
        self.assertFalse(ChangeState("github", 1, "merged", SHA, "f", "main").is_open)
        self.assertEqual((state.draft, state.mergeable, state.approved, state.checks, state.review_threads, state.url),
                         (False, None, None, (), (), None))
        with self.assertRaisesRegex(ValueError, "^change state must be one of open, merged, closed; got 'opened'$"):
            ChangeState("github", 1, "opened", SHA, "f", "main")

    def test_land_result_refused_and_state_for_every_outcome(self):
        import dataclasses

        from factonio.foundation.ports import LandResult

        fields = {f.name: (f.init, f.type) for f in dataclasses.fields(LandResult)}
        self.assertEqual((fields["refused"], fields["state"]), ((False, "bool"), (False, "str")))
        cases = {(True, True): (False, "MERGED"), (False, False): (True, "REFUSED"),
                 (True, False): (False, "QUEUED"), (False, True): (False, "MERGED")}
        for (ok, merged), expected in cases.items():
            res = LandResult(ok, "b", "merge", merged)
            with self.subTest(ok=ok, merged=merged):
                self.assertIs(res.refused, expected[0])
                self.assertEqual(res.state, expected[1])
                with self.assertRaises(dataclasses.FrozenInstanceError):
                    res.state = "X"  # type: ignore[misc]

    def test_forge_display_helpers_are_single_sourced_and_fail_closed(self):
        from factonio.repos import forge
        from factonio.foundation.vocabulary import FORGE_DISPLAY_NAMES, forge_display_name, format_change_ref

        self.assertIs(forge.format_change_ref, format_change_ref)
        self.assertIs(forge.forge_display_name, forge_display_name)
        self.assertEqual(dict(FORGE_DISPLAY_NAMES), {"github": "GitHub", "gitlab": "GitLab"})
        self.assertEqual([forge_display_name(f) for f in ("github", "gitlab", "local", None, ["github"])],
                         ["GitHub", "GitLab", None, None, None])
        self.assertEqual([format_change_ref("github", 1), format_change_ref("gitlab", 42)], ["#1", "!42"])
        for forge_id, change_id in (("github", 0), ("github", -1), ("github", True), ("gitlab", "7"), ("gitlab", 7.0),
                                    ("local", 7), (None, 7), (["github"], 7)):
            with self.subTest(forge=forge_id, change_id=change_id):
                self.assertIsNone(format_change_ref(forge_id, change_id))

    def test_port_shapes_are_frozen_with_pinned_defaults(self):
        import dataclasses

        from factonio.foundation import ports

        shapes = [v for v in vars(ports).values() if dataclasses.is_dataclass(v)]
        self.assertEqual(len(shapes), 34)
        for shape in shapes:
            self.assertTrue(shape.__dataclass_params__.frozen, shape.__name__)
        defaults = {f"{s.__name__}.{f.name}": f.default for s in shapes for f in dataclasses.fields(s)
                    if isinstance(f.default, bool)}
        self.assertEqual(defaults, {
            "RepoIdentity.local_only": False, "ReviewThread.is_review_bot": False, "ChangeState.draft": False,
            "CreateChangeReq.draft": False, "ChangeSummary.draft": False, "LandReq.delete_branch": False,
            "CloseChangeReq.delete_branch": False, "CloseChangeResult.already_closed": False, "ReportThreshold.opt_in": False,
            "DoctorCheck.required": True, "ChangeCheck.optional": False, "StackHookDefault.optional": True,
            "StackPack.optional_hooks": False, "ChangeState.had_previous_passing_ci": False,
        })
        repo = ports.RepoIdentity("github", None, "a/b", "a-b")
        with self.assertRaises(dataclasses.FrozenInstanceError):
            repo.slug = "x"  # type: ignore[misc]

    def test_registry_contract(self):
        from factonio.foundation.registries import ADAPTER_ID_RE, KNOWN_FORGE_HOSTS, Registry, UnknownAdapterError

        self.assertEqual(ADAPTER_ID_RE.pattern, "[a-z][a-z0-9-]{0,31}")
        self.assertEqual(KNOWN_FORGE_HOSTS, {"github.com": "github", "gitlab.com": "gitlab"})
        reg: Registry[Any] = Registry("forge")
        self.assertEqual((reg.kind, reg.ids(), reg.items()), ("forge", (), ()))
        for item_id in ("a", "a" + "b" * 31, "x-1"):
            reg.register(item_id, item_id)
        self.assertEqual(reg.ids(), ("a", "a" + "b" * 31, "x-1"))
        self.assertEqual(reg.items()[0], ("a", "a"))
        for bad in ("", "A", "1a", "a" * 33, "a_b", " a", None, 3):
            with self.subTest(bad=bad), self.assertRaisesRegex(
                ValueError, r"^forge adapter id must match \[a-z\]\[a-z0-9-\]\{0,31\}; got "):
                reg.register(bad, object())
        with self.assertRaisesRegex(ValueError, "^duplicate forge adapter id 'a'$"):
            reg.register("a", "other")
        self.assertEqual(reg.register_once("new", 1), 1)
        self.assertEqual(reg.register_once("new", 2), 1)
        with self.assertRaisesRegex(ValueError, "^conflicting forge adapter for id 'new': int is registered, got str$"):
            reg.register_once("new", "s")
        with self.assertRaisesRegex(ValueError, "^forge adapter id must match"):
            reg.register_once(None, 1)  # type: ignore[arg-type]
        self.assertEqual(reg.get("x-1"), "x-1")
        self.assertTrue(reg.has("a"))
        self.assertFalse(reg.has("zz"))
        self.assertFalse(reg.has(None))
        with self.assertRaisesRegex(KeyError, "unknown forge adapter 'zz' \\(registered: a, a"):
            reg.get("zz")
        with self.assertRaises(UnknownAdapterError):
            reg.get(["a"])  # type: ignore[arg-type]
        with self.assertRaisesRegex(KeyError, "registered: none"):
            Registry("x").get("a")

    def test_forge_resolution(self):
        from factonio.foundation.registries import infer_forge_from_url_host, resolve_repo_forge_id

        for entry, forge in (({}, "github"), ({"repo": "a/b", "local_only": False}, "github"), ({"forge": None}, "github"),
                             ({"repo": "Local/x"}, "local"), ({"local_only": True}, "local"),
                             ({"forge": "local", "repo": "a/b"}, "local"), ({"forge": "github", "local_only": True}, "github")):
            with self.subTest(entry=entry):
                self.assertEqual(resolve_repo_forge_id(entry), forge)
        for bad in ("", "bitbucket", 1, ["github"]):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "^forge must be one of github, gitlab, local; got "):
                resolve_repo_forge_id({"forge": bad})
        self.assertEqual(resolve_repo_forge_id(None), "github")  # type: ignore[arg-type]
        for host, forge in (("github.com", "github"), ("gitlab.com", "gitlab"), ("GitHub.com", None), ("h.io", None),
                            ("gitlab.com:443", "gitlab"), ("github.com:8443", "github"), ("h.io:443", None),
                            ("gitlab.com.evil.io", None), (None, None), (["github.com"], None)):
            self.assertEqual(infer_forge_from_url_host(host), forge)


class TestVocabularyHardening(unittest.TestCase):
    def test_fold_and_holdout_detection(self):
        from factonio.foundation.vocabulary import contains_holdout_reference, fold_text, fold_text_plain, has_holdout_reference

        self.assertEqual(fold_text("a\tb\nc\rd"), "a b c d")
        self.assertEqual(fold_text("a\u2028b\u2029c"), "a b c")
        self.assertEqual(fold_text("h\x00o\u200bld\ufe0fout"), "holdout")
        self.assertEqual(fold_text("ho\x1b[31mldout"), "holdout")
        self.assertEqual(fold_text_plain("a\tb"), "a b")
        self.assertEqual(fold_text("ＡＢ"), "AB")
        for text in ("holdout/x", "Hold-Out", "hol\tdout/x", "ho\x1b[31mldout", "x/holdouts"):
            self.assertTrue(contains_holdout_reference(text), text)
        for text in ("hold out for review", "", None, "household"):
            self.assertFalse(contains_holdout_reference(text), text)
        self.assertTrue(has_holdout_reference("x", folded="holdout"))
        self.assertFalse(has_holdout_reference("plain", folded=None))

    def test_drop_controls_branches_and_tables(self):
        from types import MappingProxyType

        from factonio.foundation.vocabulary import (
            _ANSI_SYNTAX,
            _ASCII_ANSI_DROP_TABLE,
            _ASCII_CONTROLS,
            _ASCII_DROP_TABLE,
            _drop_controls,
        )

        self.assertEqual(_ASCII_CONTROLS, (*range(32), 127))
        self.assertIsInstance(_ASCII_DROP_TABLE, MappingProxyType)
        self.assertIsInstance(_ASCII_ANSI_DROP_TABLE, MappingProxyType)
        self.assertEqual(_ASCII_DROP_TABLE[9], " ")
        self.assertEqual(sorted(_ASCII_ANSI_DROP_TABLE), sorted(set(_ASCII_CONTROLS) - {7, 9, 10, 13, 27}))
        dropped = "\x00\x7f\x85\u200b\ud800\ue000\U000e0001\U0010ffff\u034f\ufe0f\U000e0100"
        ansi, custom = _ANSI_SYNTAX, frozenset("\x00\u200b\u2028x")
        cases = [
            ("", frozenset(), ""),
            ("a\tb\nc\rd\x00\x1b\x07", frozenset(), "a b c d"),
            ("a\tb\x00\x1b\x07", ansi, "a\tb\x1b\x07"),
            ("a\tb\x00\x1b\x07", custom, "a\tb\x00"),
            ("\u00e9\t\u2028\u2029" + dropped + "\U0001f600", frozenset(), "\u00e9   \U0001f600"),
            ("\u00e9\t\x1b\x9b\x9c\x85\u2028" + dropped, ansi, "\u00e9\t\x1b\x9b\x9c "),
            ("\u00e9\t\x1b\u2028\u2029" + dropped, custom, "\u00e9\t\u2028 \x00\u200b"),
            ("\u00e9\U0001f600plain", ansi, "\u00e9\U0001f600plain"),
        ]
        for text, keep, want in cases:
            self.assertEqual(_drop_controls(text, keep), want, (text, keep))

    def test_redact_and_scrub_public(self):
        from factonio.foundation.vocabulary import HOLDOUT_REDACTED, redact_holdout_text, scrub_public

        self.assertEqual(redact_holdout_text("see holdout/a b"), HOLDOUT_REDACTED)
        self.assertEqual(redact_holdout_text("fine\ttext"), "fine text")
        self.assertEqual(scrub_public("holdout/x"), HOLDOUT_REDACTED)
        self.assertEqual(scrub_public("ok"), "ok")
        self.assertIsNone(scrub_public(float("nan")))
        self.assertIsNone(scrub_public(float("inf")))
        self.assertEqual(scrub_public(1.5), 1.5)
        self.assertEqual(scrub_public({"holdout": 1, "k": ["holdout/y", 2, (3,)]}),
                         {"k": [HOLDOUT_REDACTED, 2, [3]]})
        self.assertEqual(scrub_public(7), 7)
        self.assertIsNone(scrub_public(None))

    def test_utf8_text_and_public_hook_names(self):
        from factonio.foundation.vocabulary import is_public_hook_name, is_utf8_text

        for good in ("", "x", "é", "\U0001f600", "\ud83d\ude00".encode("utf-16", "surrogatepass").decode("utf-16")):
            self.assertTrue(is_utf8_text(good), repr(good))
        for bad in ("\ud800", "a\udfff", None, b"x", 3):
            self.assertFalse(is_utf8_text(bad), repr(bad))
        for good in ("lint", "a.b", "lint:js", "a b", "é-ok", "x" * 300, "a.", ".a"):
            self.assertTrue(is_public_hook_name(good), good)
        for bad in ("", " a", "a ", "a\tb", "a\x00", "a\u200b", "a\ud800", "/etc/passwd", "src/x", "a\\b", "C:\\W",
                    "..", "a..b", None, 3, ["a"]):
            self.assertFalse(is_public_hook_name(bad), repr(bad))

    def test_scrub_public_never_emits_unencodable_text(self):
        from factonio.foundation.vocabulary import HOLDOUT_REDACTED, scrub_public

        self.assertEqual(scrub_public("a\ud800b"), "a?b")
        self.assertEqual(scrub_public("holdout/\ud800"), HOLDOUT_REDACTED)
        self.assertEqual(scrub_public("é\U0001f600"), "é\U0001f600")
        self.assertEqual(scrub_public({"a\ud800": 1, "b": ["\udfff"], 3: "x", "holdout": 2}), {"b": ["?"], 3: "x"})
        json.dumps(scrub_public({"k": "x\ud800"}), ensure_ascii=False).encode("utf-8")

    def test_host_path_values_are_detected_and_omitted(self):
        from factonio.foundation.vocabulary import is_host_path_value, scrub_host_paths

        for host in ("/x", "~/a", "C:/x", "a/.hermes/b", "see /home/u/x", "x (/tmp/y)"):
            self.assertIs(is_host_path_value(host), True, host)
        for safe in ("feat/x", "a...b", "GET /cards", "", None, 3, ["/x"], {"k": "/x"}):
            self.assertIs(is_host_path_value(safe), False, repr(safe))
        self.assertEqual(scrub_host_paths({"a": "/x", "b": "ok", "c": ["/y", "z", {"d": "~/e", "f": 1}]}),
                         {"b": "ok", "c": ["z", {"f": 1}]})
        self.assertEqual(scrub_host_paths(("/x", "y")), ["y"])
        self.assertEqual(scrub_host_paths("/x"), "/x")

    def test_duration_and_timeout_normalization(self):
        from factonio.foundation.vocabulary import duration_or_none, timeout_or_none

        self.assertEqual(duration_or_none(0), 0.0)
        self.assertIsInstance(duration_or_none(0), float)
        self.assertEqual(duration_or_none(1.23456), 1.235)
        self.assertEqual(duration_or_none(7), 7.0)
        for bad in (-0.001, -1, float("nan"), float("inf"), float("-inf"), True, False, "1", None, [1],
                    10 ** 400, -(10 ** 400)):
            self.assertIsNone(duration_or_none(bad), bad)
        self.assertEqual(duration_or_none(10 ** 300), 1e300)
        self.assertEqual(str(duration_or_none(-0.0)), "0.0")
        self.assertEqual(str(duration_or_none(0.0004)), "0.0")
        self.assertEqual((timeout_or_none(1), timeout_or_none(600)), (1, 600))
        for bad in (0, -1, 1.0, 1.5, True, False, "60", None):
            self.assertIsNone(timeout_or_none(bad), bad)

    def test_loosening_hint_scrub(self):
        from factonio.foundation.vocabulary import norm_token_text, scrub_loosening_hints

        self.assertEqual(norm_token_text("Skip-Test now"), "skip_test_now")
        self.assertEqual(scrub_loosening_hints("refused; pass allow_stacked_merge to override", "fb"), "refused")
        self.assertEqual(scrub_loosening_hints("blocked, or skip test", "fb"), "blocked")
        self.assertEqual(scrub_loosening_hints("bypass gate", "fb"), "fb")
        self.assertEqual(scrub_loosening_hints("a; b", "fb"), "a; b")


def _panel_body(pid: str, vendor: str, *, rigor: str = "high", model: str = "m") -> str:
    return f"- Verification panel: `{pid}` (rigor=`{rigor}`, vendor=`{vendor}`, model=`{model}`)\n"


def _local_body(branch: str = "feat", sha: str = SHA, repo: str = "acme/svc", base: str = "main") -> str:
    return f"- Repository: `{repo}`\n- Local branch target: `{branch}` (base=`{base}`, head=`{sha}`)\n"


class TestVerificationParsingHardening(unittest.TestCase):
    def test_text_or_none_and_json_parsers(self):
        from factonio.verification.panel import parse_json_dict, parse_json_list, text_or_none

        self.assertIsNone(text_or_none(None))
        self.assertIsNone(text_or_none("  "))
        self.assertEqual(text_or_none(" x "), "x")
        self.assertEqual(text_or_none(0), "0")
        self.assertEqual(parse_json_list([1, "a"]), ["1", "a"])
        self.assertEqual(parse_json_list('["x"]'), ["x"])
        for raw in ("", " ", "{}", "nope", None, 5):
            self.assertEqual(parse_json_list(raw), [], raw)
        self.assertEqual(parse_json_dict({"a": 1}), {"a": 1})
        self.assertEqual(parse_json_dict('{"a": 2}'), {"a": 2})
        for raw in ("", "[]", "nope", None):
            self.assertEqual(parse_json_dict(raw), {}, raw)

    def test_verdict_resolution(self):
        from factonio.verification.panel import card_verdict, explicit_verify_verdict

        meta = lambda **m: {"metadata": json.dumps(m)}  # noqa: E731 - tiny local fixture
        self.assertIsNone(explicit_verify_verdict([]))
        self.assertEqual(explicit_verify_verdict([meta(verdict=" PASS ")]), "pass")
        self.assertEqual(explicit_verify_verdict([meta(verdict="Inconclusive")]), "inconclusive")
        self.assertEqual(explicit_verify_verdict([{"outcome": "changes_requested"}]), "reject")
        self.assertEqual(explicit_verify_verdict([{"outcome": " INCONCLUSIVE "}]), "inconclusive")
        self.assertIsNone(explicit_verify_verdict([{"outcome": "completed"}]))
        self.assertEqual(explicit_verify_verdict([meta(verdict="reject"), {"outcome": "changes_requested",
                                                                           "metadata": None}]), "reject")
        self.assertEqual(card_verdict("verify-diff", "done", []), "pass")
        self.assertIsNone(card_verdict("verify-diff", "running", []))
        self.assertEqual(card_verdict("verify-blackbox", "done", [meta(verdict="reject")]), "reject")
        self.assertIsNone(card_verdict("implement", "done", []))
        self.assertEqual(card_verdict("implement", "done", [meta(verdict="pass")]), "pass")

    def test_panel_and_arena_tags(self):
        from factonio.verification.panel import parse_arena_tag, parse_panel_tag

        self.assertEqual(parse_panel_tag(_panel_body("vp_1", "openai", model="gpt")),
                         {"panel_id": "vp_1", "rigor": "high", "vendor": "openai", "model": "gpt"})
        self.assertEqual(parse_panel_tag("- Verification panel: `vp_2` (rigor=`high`, vendor=`x`")["model"], None)
        self.assertIsNone(parse_panel_tag(None))
        self.assertIsNone(parse_panel_tag("nothing"))
        arena = "- Arena: `ar_abcdef` (role=`judge`, target=`design`, slot=`a`, vendor=`openai`, model=`m`)"
        self.assertEqual(parse_arena_tag(arena), {"arena_id": "ar_abcdef", "role": "judge", "target": "design",
                                                  "slot": "a", "vendor": "openai", "model": "m"})
        odd = "- Arena: `ar_abcdef` (role=`boss`, target=`build`, vendor=`v`"
        self.assertEqual(parse_arena_tag(odd), {"arena_id": "ar_abcdef", "role": None, "target": None,
                                                "slot": None, "vendor": "v", "model": None})
        self.assertIsNone(parse_arena_tag(None))
        self.assertIsNone(parse_arena_tag("- Arena: none"))

    def test_arena_tag_redacts_holdout_stamp_fields(self):
        from factonio.verification.panel import parse_arena_tag

        leaky = ("- Arena: `ar_abcdef` (role=`candidate`, target=`design`, slot=`holdout/s1`, "
                 "vendor=`openai`, model=`see holdout/x.md`)")
        self.assertEqual(parse_arena_tag(leaky), {"arena_id": "ar_abcdef", "role": "candidate", "target": "design",
                                                  "slot": None, "vendor": "openai", "model": None})

    def test_workstream_mode(self):
        from factonio.verification.panel import parse_workstream_mode

        self.assertEqual(parse_workstream_mode({"body": "- Mode: `perf`"}), {"mode": "perf", "report_path": None})
        self.assertIsNone(parse_workstream_mode({"body": "- Mode: `bogus`"}))
        self.assertIsNone(parse_workstream_mode({}))
        self.assertEqual(parse_workstream_mode({"title": "[Define] [Investigate] x"})["mode"], "investigate")
        self.assertEqual(parse_workstream_mode({"body": "## Refactor Contract (behavior preservation)  \nx"}),
                         {"mode": "refactor", "report_path": None})
        body = "- Mode: `investigate`\n- Investigation report path: ` r.md `\n"
        self.assertEqual(parse_workstream_mode({"body": body})["report_path"], "r.md")
        runs = [{"metadata": json.dumps({"report_path": " out.md "})}]
        self.assertEqual(parse_workstream_mode({"body": "- Mode: `investigate`"}, runs)["report_path"], "out.md")
        blank = [{"metadata": json.dumps({"report_path": "  "})}]
        self.assertIsNone(parse_workstream_mode({"body": "- Mode: `investigate`"}, blank)["report_path"])
        self.assertIsNone(parse_workstream_mode({"body": "- Mode: `investigate`"}, [{"metadata": "{}"}])["report_path"])
        self.assertIsNone(parse_workstream_mode({"body": "- Mode: `perf`"}, runs)["report_path"])
        self.assertEqual(parse_workstream_mode({"body": "- Workstream Mode: `quick`"}), {"mode": "quick", "report_path": None})
        both = "- Workstream Mode: `bug`\n- Mode: `bug`\n"
        self.assertEqual(parse_workstream_mode({"body": both})["mode"], "bug")
        for bad in ("- Workstream Mode: `chaos`", "- Workstream mode: `bug`", "- Workstream  Mode: `bug`",
                    "-  Mode: `bug`", "- Workstream Mode: `bug` x", "x- Workstream Mode: `bug`"):
            self.assertIsNone(parse_workstream_mode({"body": bad}), bad)

    def test_verdict_bucket(self):
        from factonio.verification.panel import verdict_bucket

        self.assertIsNone(verdict_bucket(None))
        self.assertIsNone(verdict_bucket("  "))
        self.assertEqual(verdict_bucket(" Reject "), "reject")
        self.assertEqual(verdict_bucket("changes_requested"), "reject")
        self.assertEqual(verdict_bucket("PASS"), "pass")
        self.assertEqual(verdict_bucket("maybe"), "inconclusive")

    def test_classify_phase(self):
        from factonio.verification.panel import classify_phase

        for skill, phase in (("factonio:verify-diff", "verify-code"), ("factonio:verify-blackbox", "verify-behavior"),
                             ("factonio:define", "define"), ("factonio:design", "design"),
                             ("factonio:implement", "build")):
            self.assertEqual(classify_phase({"skills": json.dumps([skill.upper()])}), phase)
        for title, phase in (("[define] x", "define"), ("Definition: x", "define"), ("[design] y", "design"),
                             ("UI design: z", "design"), ("[verify:diff] p", "verify-code"),
                             ("Diff check of", "verify-code"), ("[verify:blackbox] q", "verify-behavior"),
                             ("Black-box run", "verify-behavior"), ("[implement] w", "build"),
                             ("misc", "other"), ("", "other")):
            self.assertEqual(classify_phase({"title": title}), phase, title)
        self.assertEqual(classify_phase({}), "other")

    def test_pr_refs(self):
        from factonio.verification.panel import extract_pr_ref, pr_ref_from_text

        url = "https://github.com/a/b/pull/7"
        self.assertEqual(pr_ref_from_text({"result": f"see {url}"}), {"repo": "a/b", "number": 7, "change_id": 7, "url": url})
        self.assertEqual(pr_ref_from_text({"title": "x", "body": "fix c/d#12"}),
                         {"repo": "c/d", "number": 12, "change_id": 12, "url": None})
        self.assertIsNone(pr_ref_from_text({}))
        runs = [{"metadata": json.dumps({"pr_number": 3, "repo": "e/f"})}, {"metadata": json.dumps({"pr_url": url})}]
        self.assertEqual(extract_pr_ref({}, runs)["number"], 7)
        self.assertEqual(extract_pr_ref({}, runs[:1]), {"repo": "e/f", "number": 3, "change_id": 3, "url": None})
        self.assertEqual(extract_pr_ref({"body": "g/h#9"}, [{"metadata": json.dumps({"pr_number": 3})}])["repo"], "g/h")

    def test_nested_and_gitlab_change_refs_keep_the_full_path_and_never_synthesize_a_url(self):
        from factonio.verification.panel import extract_pr_ref, pr_ref_from_text

        for ref in ("group/sub/app#1", "group/sub/app!1", "[verify:code] group/sub/app#1", "`group/sub/app!1`"):
            self.assertEqual(pr_ref_from_text({"title": ref}),
                             {"repo": "group/sub/app", "number": 1, "change_id": 1, "url": None}, ref)
        for spoof in ("https://gitlab.com/group/sub/app#1", "ssh://h/group/sub/app!1", "group//app#1",
                      "https://example.test/?next=group/sub/app!4", "https://e.x/p#group/sub/app#4",
                      "see (https://e.x/?a=1&next=o/r#4).", "`https://e.x/?next=group/sub/app!4`"):
            self.assertIsNone(pr_ref_from_text({"title": spoof}), spoof)
        for label in ("PR:group/sub/app#4", "(group/sub/app!4)", "`group/sub/app#4`",
                      "https://e.x/?next=c/d!9 then group/sub/app!4", "[group/sub/app!4](https://e.x/?n=c/d!9)"):
            self.assertEqual(pr_ref_from_text({"body": label}),
                             {"repo": "group/sub/app", "number": 4, "change_id": 4, "url": None}, label)
        mr = "https://gitlab.internal:8443/group/sub/app/-/merge_requests/4"
        self.assertEqual(extract_pr_ref({}, [{"metadata": json.dumps({"published_pr": mr})}]),
                         {"repo": "group/sub/app", "number": 4, "change_id": 4, "url": mr})
        self.assertEqual(pr_ref_from_text({"body": f"see ({mr})."})["repo"], "group/sub/app")
        for bad in (mr + "/diffs", mr.replace("/-/", "/"), "http://gitlab.com/a/b/-/merge_requests/4",
                    "https://gitlab.com/a/-/merge_requests/4", "https://gitlab.com/a/b/-/merge_requests/0"):
            self.assertIsNone(extract_pr_ref({}, [{"metadata": json.dumps({"pr_url": bad})}]), bad)
        self.assertEqual(extract_pr_ref({}, [{"metadata": json.dumps({"pr_number": 2, "repo": "g/s/a"})}]),
                         {"repo": "g/s/a", "number": 2, "change_id": 2, "url": None})

    def test_pr_refs_are_anchored_and_numbers_strict(self):
        from factonio.verification.panel import extract_pr_ref, pr_ref_from_text

        url = "https://github.com/o/r/pull/42"
        def meta(**kw: object) -> list[dict[str, str]]:
            return [{"metadata": json.dumps(kw)}]

        self.assertEqual(extract_pr_ref({}, meta(published_pr=url)), {"repo": "o/r", "number": 42, "change_id": 42, "url": url})
        for spoof in (f"https://attacker.example/?x={url}", f"{url}/files", f" {url}", url + "0" * 17, "https://github.com/o/r/pull/0"):
            self.assertIsNone(extract_pr_ref({}, meta(pr_url=spoof)), spoof)
        for bad in (True, "42", "abc", 4.0, 0, -1, None, [42]):
            self.assertIsNone(extract_pr_ref({}, meta(pr_number=bad, repo="o/r")), bad)
        self.assertEqual(extract_pr_ref({}, meta(pr_number=5, repo="o/r")),
                         {"repo": "o/r", "number": 5, "change_id": 5, "url": None})
        for prefix in ("", "see ", "(", "PR: ", "\n"):
            self.assertEqual(pr_ref_from_text({"body": f"{prefix}{url}."}), {"repo": "o/r", "number": 42, "change_id": 42, "url": url})
        for prefix in ("=", "?", "&", "/", "a", "Z", "9", "_", ".", "-"):
            self.assertIsNone(pr_ref_from_text({"body": f"x{prefix}{url}"}), prefix)
        self.assertIsNone(pr_ref_from_text({"result": "https://github.com/o/r/pull/" + "9" * 19}))
        self.assertEqual(pr_ref_from_text({"result": "https://github.com/o/r/pull/" + "9" * 18})["number"], int("9" * 18))
        self.assertIsNone(pr_ref_from_text({"result": "https://github.com/o/r/pull/07"}))
        for text in ("o/r#0", "o/r#" + "1" * 19):
            self.assertIsNone(pr_ref_from_text({"body": text}), text)
        self.assertEqual(pr_ref_from_text({"body": "o/r#" + "1" * 18})["number"], int("1" * 18))
        # Whole-token scan: a PR URL inside another URL never counts, whatever punctuation precedes it.
        for spoof in (f"https://attacker.example/?x=({url})", f"https://attacker.example/?x=;{url}", f"x<{url}>",
                      f"[x](https://a.example/?u={url})", f"https://a.example/?x=([x]({url}))", f"[{url}](https://e.x)",
                      f"x[{url}]", f"a]({url})"):
            self.assertIsNone(pr_ref_from_text({"body": spoof}), spoof)
        for wrapped in (f"({url})", f"<{url}>", f"[{url}]", f"{{{url}}}", f"\"{url}\"", f"'{url}'", f"`{url}`",
                        f"**{url}**", f"_{url}_", f"~{url}~", f"{url},", f"{url};", f"{url}:", f"{url}!", f"{url}?",
                        f"[PR 42]({url})", f"([PR 42]({url}))", f"<[x]({url})>", f"{{[x]({url})", f"\"[x]({url})",
                        f"'[x]({url})", f"`[x]({url})", f"*[x]({url})", f"_[x]({url})", f"~[x]({url})", f"[x]\n{url}"):
            self.assertEqual(pr_ref_from_text({"body": f"See {wrapped}"}), {"repo": "o/r", "number": 42, "change_id": 42, "url": url}, wrapped)
        self.assertEqual(pr_ref_from_text({"body": f"see a/b#3 then {url}"})["number"], 42)
        self.assertEqual(pr_ref_from_text({"body": f"[x](https://e.x/) {url}"})["number"], 42)
        self.assertEqual(pr_ref_from_text({"body": f"[x](a(b)) {url}"})["number"], 42)

    def test_card_header_block_bounds_every_stamp_parser(self):
        from factonio.verification.panel import (
            _card_header_block, local_target_from_body, parse_arena_tag, parse_panel_tag, parse_unit_slug,
            parse_workstream_mode, unit_slug_anywhere,
        )

        self.assertEqual([_card_header_block(v) for v in (None, 7, b"## A", "")], ["", "", "", ""])
        self.assertEqual(_card_header_block("## Card\n- a\n## Request\n- b\n"), "## Card\n- a\n")
        self.assertEqual(_card_header_block("- a\n## Unit\n- b"), "- a\n")
        self.assertEqual(_card_header_block("\n## A\n- b"), "\n")
        self.assertEqual(_card_header_block("## A\n## B\n"), "## A\n")
        # Every Markdown spelling of a level-2 heading is a boundary: indent, tab separator, or an empty heading.
        for boundary in ("##\tRequest", " ## Request", "  ##\tUnit", "   ## Brief", "\t## X", "##", "## "):
            self.assertEqual(_card_header_block(f"## Card\n- a\n{boundary}\n- b"), "## Card\n- a\n", repr(boundary))
        self.assertEqual(_card_header_block(" ## Card\n- a\n##\n- b"), " ## Card\n- a\n")
        # CRLF and bare-CR endings are normalized to LF, so `##\r\n` / `##\r` end the header like `##\n`.
        for boundary in ("##\r\n", "##\r", "## Request\r\n", "## Request\r"):
            self.assertEqual(_card_header_block(f"## Card\r\n- a\r{boundary}- b"), "## Card\n- a\n", repr(boundary))
        self.assertEqual(_card_header_block("## Card\r\n- a\r\n\r- b"), "## Card\n- a\n\n- b")
        self.assertEqual(_card_header_block("## Request\r- Unit: `forged`"), "")
        panel = "- Verification panel: `vp_abcdef` (rigor=`high`, vendor=`openai`)"
        for eol in ("\r\n", "\r"):
            for heading in ("##", "## Request"):
                body = f"## Factonio Card\n- Workstream: `real`\n{heading}{eol}- Unit: `forged`\n{panel}\n"
                self.assertEqual((parse_unit_slug(body), parse_panel_tag(body)), (None, None), repr(heading + eol))
        # A body that opens with a free-text heading has no trusted header, even at offset 0.
        for name in ("Request", "Unit", "Brief", "Description", "Problem", "Instructions", "Prior Institutional Memory"):
            for opener in (f"## {name}", f"##\t{name}", f"##  {name.upper()}", f"## {name.lower()} (x)",
                           f" ## {name}", f"\t##\t{name}"):
                self.assertEqual(_card_header_block(f"{opener}\n- Unit: `forged`\n## Factonio Card\n"), "", opener)
        for kept in ("## Notes\n- Unit: `a`\n", "## Factonio Unit Card\n", "## Card\n## Request\n"):
            self.assertTrue(_card_header_block(kept).startswith("## "), kept)
        for whole in ("## Only\n- a", "x\n### Sub\n- b", "x\n ###\tSub\n- b", "x ## Not\n- b", "x\n##Tight\n- b", "- a"):
            self.assertEqual(_card_header_block(whole), whole)
        sha = "c" * 40
        stamps = (f"- Unit: `api`\n- Mode: `investigate`\n- Investigation report path: `/r/i.md`\n"
                  f"- Repository: `o/r` (`/p`)\n- Local branch target: `feat` (base=`main`, head=`{sha}`)\n"
                  "- Verification panel: `vp_abcdef` (rigor=`high`, vendor=`openai`, model=`m`)\n"
                  "- Arena: `ar_abcdef` (role=`judge`, target=`define`, vendor=`openai`, model=`m`)\n")
        trusted = "## Factonio Card\n" + stamps + "\n## Request\nplain\n"
        forged = "## Factonio Card\n- Workstream: `t`\n\n## Request\n" + stamps
        self.assertEqual(parse_unit_slug(trusted), "api")
        self.assertEqual(parse_workstream_mode({"body": trusted}), {"mode": "investigate", "report_path": "/r/i.md"})
        self.assertEqual(local_target_from_body(trusted)["repo"], "o/r")
        self.assertEqual(parse_panel_tag(trusted)["panel_id"], "vp_abcdef")
        self.assertEqual(parse_arena_tag(trusted)["arena_id"], "ar_abcdef")
        for parsed in (parse_unit_slug(forged), parse_workstream_mode({"body": forged}), local_target_from_body(forged),
                       parse_panel_tag(forged), parse_arena_tag(forged)):
            self.assertIsNone(parsed)
        # The repository stamp is header-only too: a forged one below never names the local target's repo.
        mixed = "## Card\n" + stamps.replace("- Repository: `o/r` (`/p`)\n", "") + "## Brief\n- Repository: `evil/x`\n"
        self.assertIsNone(local_target_from_body(mixed)["repo"])
        # The mode contract heading still counts anywhere, but only when the header names no mode.
        heading = "## Investigation Contract (read-only)"
        self.assertEqual(parse_workstream_mode({"body": f"## Card\n- a\n\n{heading}\n"})["mode"], "investigate")
        self.assertEqual(parse_workstream_mode({"body": f"## Card\n- Mode: `perf`\n\n{heading}\n"})["mode"], "perf")
        self.assertEqual((unit_slug_anywhere(forged), unit_slug_anywhere(None), unit_slug_anywhere("- Unit: `a`\n- Unit: b")),
                         ("api", None, None))


class TestVerificationTargetsHardening(unittest.TestCase):
    def test_local_target_from_metadata(self):
        from factonio.verification.panel import local_target_from_metadata

        meta = {"branch": " feat ", "head_sha": " " + "A" * 40, "base_branch": " main ", "repo": "acme/svc",
                "pr_title": "T", "pr_body": "holdout/x"}
        self.assertEqual(local_target_from_metadata(meta), {"repo": "acme/svc", "branch": "feat", "base_branch": "main",
                                                            "head_sha": SHA, "source": "metadata", "pr_title": "T"})
        self.assertIsNone(local_target_from_metadata({**meta, "pr_number": 1}))
        self.assertIsNone(local_target_from_metadata({**meta, "published_pr": "u"}))
        self.assertIsNone(local_target_from_metadata({**meta, "pr_url": "u"}))
        for bad in ({"branch": "  "}, {"branch": 5}, {"head_sha": 5}, {"head_sha": "abc"}, {"branch": "a b"},
                    {"branch": "a`b"}):
            self.assertIsNone(local_target_from_metadata({**meta, **bad}), bad)
        sparse = local_target_from_metadata({"branch": "x", "head_sha": SHA, "repo": " ", "base_branch": " ",
                                             "pr_title": " "})
        self.assertEqual((sparse["repo"], sparse["base_branch"]), (None, None))
        self.assertNotIn("pr_title", sparse)

    def test_local_target_from_body_and_extract(self):
        from factonio.verification.panel import card_targets, extract_local_target, local_target_from_body

        self.assertEqual(local_target_from_body(_local_body()), {"repo": "acme/svc", "branch": "feat",
                                                                 "base_branch": "main", "head_sha": SHA,
                                                                 "source": "card"})
        self.assertIsNone(local_target_from_body(None))
        self.assertIsNone(local_target_from_body("- Repository: `a/b`"))
        no_repo = local_target_from_body("- Local branch target: `f` (base=`m`, head=`" + SHA + "`)")
        self.assertIsNone(no_repo["repo"])
        good = {"metadata": json.dumps({"branch": "x", "head_sha": SHA})}
        pr = {"metadata": json.dumps({"pr_number": 2, "repo": "a/b"})}
        self.assertEqual(extract_local_target({"body": _local_body()}, [good])["source"], "card")
        self.assertEqual(extract_local_target({}, [good])["branch"], "x")
        self.assertIsNone(extract_local_target({}, [good, pr]))
        self.assertEqual(extract_local_target({}, [pr, good])["branch"], "x")
        self.assertIsNone(extract_local_target({}, [{"metadata": "{}"}]))
        self.assertEqual(card_targets({"body": _local_body()}, [pr]), (None, local_target_from_body(_local_body())))
        verify = {"skills": json.dumps(["factonio:verify-diff"])}
        self.assertEqual(card_targets(verify, [good, pr])[0]["number"], 2)
        self.assertEqual(card_targets(verify, [good]), (None, None))
        self.assertEqual(card_targets({}, [pr, good])[1]["branch"], "x")
        self.assertEqual(card_targets({}, [good, pr])[0]["number"], 2)
        self.assertEqual(card_targets({"body": "a/b#5"}, [{"metadata": "{}"}]), (pr_ref := {
            "repo": "a/b", "number": 5, "change_id": 5, "url": None}, None))
        self.assertEqual(pr_ref["number"], 5)


def _lane(status: str, verdict: Optional[str], vendor: Optional[str], **extra: Any) -> dict[str, Any]:
    return {"status": status, "verdict": verdict, "vendor": vendor, "phase": "verify-diff", **extra}


class TestPanelAggregationHardening(unittest.TestCase):
    def test_consensus_rules(self):
        from factonio.verification.panel import aggregate_panel_verdicts as agg

        two = [_lane("done", "pass", "openai", task_id="t1"), _lane("done", " PASS ", "anthropic", task_id="t2")]
        res = agg(two)
        self.assertEqual((res["consensus"], res["merge_allowed"], res["vendors"]), ("pass", True,
                                                                                   ["anthropic", "openai"]))
        self.assertEqual(res["reason"], "all 2 lanes passed across 2 vendor families")
        self.assertEqual((res["lane_count"], res["completed_count"], res["distinct_vendor_count"]), (2, 2, 2))
        self.assertEqual(res["verdicts"]["pass"], ["verify-diff/openai (t1)", "verify-diff/anthropic (t2)"])
        self.assertFalse(res["has_disagreement"])
        self.assertIsNone(res["disagreement_summary"])
        one_vendor = agg([_lane("done", "pass", "openai"), _lane("done", "pass", "OpenAI")])
        self.assertEqual(one_vendor["consensus"], "inconclusive")
        self.assertIn("across 1 known vendor family;", one_vendor["reason"])
        single = agg([_lane("done", "pass", "openai")])
        self.assertEqual(single["consensus"], "inconclusive")
        self.assertIn("degenerate panel: 1 lane(s) across 1 known vendor family", single["reason"])
        unknown = agg([_lane("done", "pass", "unknown"), _lane("done", "pass", None)])
        self.assertIn("across 0 known vendor families", unknown["reason"])
        self.assertEqual(agg([])["consensus"], "inconclusive")
        pending = agg([_lane("running", "pass", "openai"), _lane("done", "pass", "google")])
        self.assertEqual((pending["consensus"], pending["verdicts"]["pending"]), ("pending", ["verify-diff/openai"]))
        self.assertEqual(pending["reason"], "1 lane(s) still pending")
        blank = agg([_lane("done", "  ", "openai"), _lane("done", "pass", "google")])
        self.assertEqual((blank["consensus"], blank["lanes"][0]["verdict"]), ("pending", None))
        early_reject = agg([_lane("running", "reject", "openai"), _lane("done", "pass", "google")])
        self.assertEqual((early_reject["consensus"], early_reject["reason"]), ("reject", "1 lane(s) rejected"))
        inc = agg([_lane("done", "huh", "openai"), _lane("done", "pass", "google")])
        self.assertEqual((inc["consensus"], inc["reason"]), ("inconclusive", "1 lane(s) inconclusive"))
        self.assertEqual(agg([None, _lane("done", "pass", "google")])["lane_count"], 2)  # type: ignore[list-item]

    def test_disagreement_and_evidence(self):
        from factonio.verification.panel import aggregate_panel_verdicts as agg

        long = "x " * 200
        lanes = [_lane("done", "pass", "openai", task_id="t1"),
                 _lane("done", "reject", "google", task_id="t2",
                       findings=[{"issue": "bad thing"}, "plain", {"other": 1}, long, {}],
                       disclosed_limits="limit one"),
                 _lane("running", None, "xai", task_id="t3")]
        res = agg(lanes)
        self.assertTrue(res["has_disagreement"])
        summary = res["disagreement_summary"]
        self.assertTrue(summary.startswith("Panel lanes disagree -- pass: verify-diff/openai (t1); reject: "
                                           "verify-diff/google (t2). Dissenting evidence: "), summary)
        self.assertIn("[verify-diff/google (t2)] finding: bad thing; [verify-diff/google (t2)] finding: plain; "
                      "[verify-diff/google (t2)] finding: {\"other\": 1}; ", summary)
        self.assertIn(" (+1 more) (1 lane(s) still pending).", summary)
        self.assertTrue(summary.endswith("."))
        excerpt = summary.split("finding: ")[4].split(" (+")[0]
        self.assertEqual(len(excerpt), 160)
        self.assertTrue(excerpt.endswith("x..."))
        self.assertEqual(len(res["findings"]), 5)
        self.assertEqual(res["disclosed_limits"], [{"lane": "verify-diff/google (t2)", "vendor": "google",
                                                    "phase": "verify-diff", "item": "limit one"}])
        exact = agg([_lane("done", "pass", "a"), _lane("done", "reject", "b", findings=["y" * 160])])
        self.assertIn("finding: " + "y" * 160 + ".", exact["disagreement_summary"])
        four = agg([_lane("done", "pass", "a"), _lane("done", "reject", "b", findings=["1", "2", "3", "4"])])
        self.assertNotIn("more)", four["disagreement_summary"])
        five = agg([_lane("done", "pass", "a"), _lane("done", "reject", "b", findings=["1", "2", "3", "4", "5"])])
        self.assertIn("finding: 4 (+1 more).", five["disagreement_summary"])
        quiet = agg([_lane("done", "pass", "a"), _lane("done", "reject", "b")])
        self.assertEqual(quiet["disagreement_summary"], "Panel lanes disagree -- pass: verify-diff/a; reject: "
                                                        "verify-diff/b.")

    def test_summarize_panel_expected_lanes(self):
        from factonio.verification.panel import summarize_panel

        lanes = [_lane("done", "pass", "openai", task_id="t1", workstream="ten", seq=3, created_at=5.0,
                       pr={"number": 1}), _lane("done", "pass", "google", task_id="t2", seq=4, created_at=2.0)]
        ok = summarize_panel("vp_1", lanes, expected_lane_ids=["t1", "t2"])
        self.assertEqual((ok["consensus"], ok["missing_lane_ids"], ok["expected_lane_count"]), ("pass", [], 2))
        self.assertEqual((ok["workstream"], ok["pr"], ok["seq"], ok["created_at"]), ("ten", {"number": 1}, 4, 2.0))
        short = summarize_panel("vp_1", lanes, expected_lane_ids=["t1", "t2", "t3", "t3"])
        self.assertEqual((short["consensus"], short["merge_allowed"], short["missing_lane_ids"]),
                         ("inconclusive", False, ["t3"]))
        self.assertEqual(short["reason"], "1 of 3 spawned panel lane(s) missing or unparseable: t3; the panel "
                                          "cannot pass without every lane")
        self.assertEqual(short["disagreement_summary"], short["reason"] + ".")
        self.assertEqual(short["disclosed_limits"][-1]["item"], "Expected panel lane t3 missing or unparseable")
        rejected = summarize_panel("vp_1", [_lane("done", "reject", "a", task_id="t1"),
                                            _lane("done", "pass", "b", task_id="t2")], expected_lane_ids=["t1", "t9"])
        self.assertEqual(rejected["consensus"], "reject")
        self.assertTrue(rejected["disagreement_summary"].endswith("the panel cannot pass without every lane."))
        self.assertIn(". 1 of 2 spawned", rejected["disagreement_summary"])
        bare = summarize_panel("vp_2", [])
        self.assertEqual((bare["workstream"], bare["created_at"], bare["seq"], bare["expected_lane_count"]),
                         (None, None, 0, None))


def _make_board(path: Path, tasks: list[dict[str, Any]], runs: list[tuple[str, dict[str, Any], str]],
                *, run_extras: bool = True) -> None:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE tasks (id TEXT, title TEXT, assignee TEXT, status TEXT, tenant TEXT, skills TEXT, "
                 "created_at REAL, result TEXT, body TEXT)")
    extra = ", summary TEXT, error TEXT" if run_extras else ""
    conn.execute(f"CREATE TABLE task_runs (id INTEGER PRIMARY KEY, task_id TEXT, started_at REAL, ended_at REAL, "
                 f"outcome TEXT, metadata TEXT{extra})")
    for i, t in enumerate(tasks):
        conn.execute("INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (t["id"], t.get("title", ""), t.get("assignee", "factonio"), t.get("status", "done"),
                      t.get("workstream", "ten"), json.dumps(t.get("skills", [])), t.get("created_at", float(i)),
                      None, t.get("body", "")))
    for task_id, meta, outcome in runs:
        conn.execute("INSERT INTO task_runs (task_id, started_at, ended_at, outcome, metadata) VALUES (?, 0, 1, ?, ?)",
                     (task_id, outcome, json.dumps(meta)))
    conn.commit()
    conn.close()


DIFF = ["factonio:verify-diff"]
BB = ["factonio:verify-blackbox"]


class TestVerificationBoardHardening(unittest.TestCase):
    def test_load_runs_by_task_selects_optional_columns(self):
        from factonio.foundation.store_kanban import open_kanban_ro
        from factonio.verification.panel import load_runs_by_task

        with isolated_hermes_home() as home:
            for extras in (True, False):
                db = home / f"b{extras}.db"
                _make_board(db, [{"id": "t1"}], [("t1", {"a": 1}, "completed"), ("t1", {}, "x")], run_extras=extras)
                conn = open_kanban_ro(db)
                assert conn is not None
                runs = load_runs_by_task(conn, ["t1", "t2"])
                conn.close()
                self.assertEqual([r["outcome"] for r in runs["t1"]], ["completed", "x"])
                self.assertEqual("summary" in runs["t1"][0], extras)
                self.assertNotIn("t2", runs)

    def test_load_panel_lanes_filters(self):
        from factonio.verification.panel import load_panel_lanes

        with isolated_hermes_home() as home:
            db = home / "kanban.db"
            self.assertEqual(load_panel_lanes(db), {})
            pr_meta = {"pr_number": 4, "repo": "a/b", "verdict": "pass", "findings": ["f"], "disclosed_limits": "x"}
            _make_board(db, [
                {"id": "p1", "skills": DIFF, "body": _panel_body("vp_a", "openai"), "workstream": "ten"},
                {"id": "p2", "skills": BB, "body": _panel_body("vp_a", "google"), "workstream": "other"},
                {"id": "p3", "skills": DIFF, "body": _panel_body("vp_b", "xai") + _local_body(), "workstream": "ten"},
                {"id": "p4", "skills": DIFF, "body": _panel_body("vp_c", "x"), "assignee": "someone"},
                {"id": "p5", "skills": DIFF, "body": "no panel"},
            ], [("p1", pr_meta, "completed"), ("p2", {**pr_meta, "pr_number": 5}, "completed")])
            grouped = load_panel_lanes(db)
            self.assertEqual(sorted(grouped), ["vp_a", "vp_b"])
            lane = grouped["vp_a"][0]
            self.assertEqual((lane["task_id"], lane["verdict"], lane["vendor"], lane["findings"],
                              lane["disclosed_limits"]), ("p1", "pass", "openai", ["f"], []))
            self.assertEqual(sorted(load_panel_lanes(db, workstream="ten")), ["vp_a", "vp_b"])
            self.assertEqual(len(load_panel_lanes(db, workstream="ten")["vp_a"]), 1)
            self.assertEqual(sorted(load_panel_lanes(db, panel_ids=["vp_b"])), ["vp_b"])
            self.assertEqual([x["task_id"] for x in load_panel_lanes(db, pr_number=5)["vp_a"]], ["p2"])
            self.assertNotIn("vp_b", load_panel_lanes(db, pr_number=4))
            self.assertEqual(sorted(load_panel_lanes(db, branch="feat")), ["vp_b"])
            self.assertEqual(load_panel_lanes(db, branch="other"), {})
            self.assertEqual(load_panel_lanes(db, panel_ids=["vp_zzz"]), {})
            self.assertEqual(sorted(load_panel_lanes(db, assignee="someone")), ["vp_c"])
            (home / "bad.db").write_text("not sqlite", encoding="utf-8")
            self.assertEqual(load_panel_lanes(home / "bad.db"), {})

    def test_load_panel_lanes_skips_sql_prefilter_false_positives(self):
        from factonio.verification.panel import load_panel_lanes

        with isolated_hermes_home() as home:
            db = home / "kanban.db"
            _make_board(db, [
                {"id": "m1", "skills": DIFF, "body": "- Verification panel: `vp_broken` (malformed)\n"},
                {"id": "o1", "skills": DIFF, "body": _panel_body("vp_other", "openai") + "Ref `vp_b`\n"},
                {"id": "b1", "skills": BB, "body": _panel_body("vp_b", "google")},
            ], [])
            grouped = load_panel_lanes(db)
            self.assertEqual(sorted(grouped), ["vp_b", "vp_other"])
            self.assertEqual([x["task_id"] for x in grouped["vp_b"]], ["b1"])
            only_b = load_panel_lanes(db, panel_ids=["vp_b"])
            self.assertEqual(sorted(only_b), ["vp_b"])
            self.assertEqual([x["task_id"] for x in only_b["vp_b"]], ["b1"])
            self.assertEqual(load_panel_lanes(db, panel_ids=["vp_broken"]), {})


def _status(db: Path, **kw: Any) -> dict[str, Any]:
    from factonio.verification.panel import local_branch_verification_status

    args = {"repo": "acme/svc", "branch": "feat", "head_sha": SHA, **kw}
    return local_branch_verification_status(db, **args)


class TestLocalBranchStatusHardening(unittest.TestCase):
    def _board(self, home: Path, cards: list[tuple[str, list[str], str, Optional[str]]], *,
               body: Optional[str] = None) -> Path:
        db = home / "kanban.db"
        tasks = [{"id": tid, "skills": skills, "status": status, "body": body or _local_body()}
                 for tid, skills, status, _ in cards]
        runs = [(tid, {"verdict": verdict} if verdict else {}, "completed") for tid, _, _, verdict in cards]
        _make_board(db, tasks, runs)
        return db

    def test_invalid_targets_and_missing_board(self):
        with isolated_hermes_home() as home:
            db = home / "kanban.db"
            for kw in ({"repo": " "}, {"branch": " "}, {"head_sha": "abc"}, {"repo": None}, {"head_sha": None},
                       {"branch": None}):
                self.assertTrue(_status(db, **kw)["reason"].startswith("Invalid verification target"), kw)
            res = _status(db)
            self.assertEqual((res["verified"], res["mode"], res["consensus"]), (False, "none", "none"))
            self.assertEqual(res["reason"], "kanban.db not found: no local verification recorded.")
            (home / "kanban.db").write_text("garbage", encoding="utf-8")
            self.assertEqual(_status(db)["reason"], "kanban.db unreadable: local verification cannot be confirmed.")

    def test_standard_pair(self):
        with isolated_hermes_home() as home:
            db = self._board(home, [("d1", DIFF, "done", "pass"), ("b1", BB, "done", "pass")])
            res = _status(db, head_sha="A" * 40, repo=" ACME/svc ")
            self.assertEqual((res["verified"], res["mode"], res["consensus"], res["base_branch"]),
                             (True, "standard", "pass", "main"))
            self.assertEqual(res["reason"], f"verify-code and verify-behavior passed at {SHA}.")
            self.assertEqual([lane["task_id"] for lane in res["lanes"]], ["d1", "b1"])
            self.assertNotIn("_base", res["lanes"][0])
            self.assertEqual(_status(db, branch="other")["reason"], f"No local verification cards found for other at {SHA}.")
            self.assertFalse(_status(db, head_sha=SHA2)["verified"])
            self.assertFalse(_status(db, repo="x/y")["verified"])
            self.assertTrue(_status(db, workstream="ten")["verified"])
            self.assertFalse(_status(db, workstream="nope")["verified"])

    def test_standard_pair_incomplete_or_blocked(self):
        with isolated_hermes_home() as home:
            only_diff = _status(self._board(home, [("d1", DIFF, "done", "pass")]))
            self.assertEqual((only_diff["consensus"], only_diff["reason"]),
                             ("pending", "Local verification incomplete: missing a done explicit pass for "
                                         "verify-behavior."))
        with isolated_hermes_home() as home:
            only_bb = _status(self._board(home, [("b1", BB, "done", "pass")]))
            self.assertIn("for verify-code.", only_bb["reason"])
        with isolated_hermes_home() as home:
            extra = _status(self._board(home, [("d1", DIFF, "done", "pass"), ("b1", BB, "done", "pass"),
                                               ("d2", DIFF, "running", None)]))
            self.assertEqual(extra["reason"], "Local verification incomplete: a card is not done with an explicit pass.")
        with isolated_hermes_home() as home:
            undone = _status(self._board(home, [("d1", DIFF, "running", "pass"), ("b1", BB, "done", "pass")]))
            self.assertFalse(undone["verified"])
        with isolated_hermes_home() as home:
            rejected = _status(self._board(home, [("d1", DIFF, "done", "pass"), ("b1", BB, "done", "reject"),
                                                  ("b2", BB, "done", "maybe")]))
            self.assertEqual((rejected["consensus"], rejected["reason"]),
                             ("reject", "2 standard verification card(s) rejected or were inconclusive at this SHA: "
                                        "b1, b2"))
        with isolated_hermes_home() as home:
            inconclusive = _status(self._board(home, [("d1", DIFF, "done", "pass"), ("b1", BB, "done", "maybe")]))
            self.assertEqual(inconclusive["consensus"], "inconclusive")
        with isolated_hermes_home() as home:
            db = home / "kanban.db"
            _make_board(db, [{"id": "d1", "skills": DIFF, "body": _local_body()},
                             {"id": "b1", "skills": BB, "body": _local_body(base="dev")}],
                        [("d1", {"verdict": "pass"}, "c"), ("b1", {"verdict": "pass"}, "c")])
            self.assertEqual(_status(db)["reason"], "Conflicting verified base branches: dev, main.")
        with isolated_hermes_home() as home:
            db = home / "kanban.db"
            _make_board(db, [{"id": "i1", "skills": ["factonio:implement"], "body": _local_body()}], [])
            self.assertTrue(_status(db)["reason"].startswith("No local verification cards"))

    def test_panel_mode(self):
        from factonio.trail import log_decision

        with isolated_hermes_home() as home:
            db = home / "kanban.db"
            trail = init_trail_store(home / "trail.db")
            body = _local_body()
            _make_board(db, [{"id": "d1", "skills": DIFF, "body": _panel_body("vp_a", "openai") + body},
                             {"id": "b1", "skills": BB, "body": _panel_body("vp_a", "google") + body}],
                        [("d1", {"verdict": "pass"}, "c"), ("b1", {"verdict": "pass"}, "c")])
            res = _status(db, trail_db=trail)
            self.assertEqual((res["mode"], res["verified"], res["panel_id"]), ("panel", False, "vp_a"))
            self.assertEqual(res["reason"], "Panel vp_a has no recorded lane roster (spawn_verify); it cannot be "
                                            "confirmed complete.")
            log_decision("other", workstream="ten", phase="verify", evidence={"panel_id": "vp_a"}, db_path=trail)
            log_decision("spawn_verify", workstream="ten", phase="verify", evidence={"panel_id": "vp_zz"}, db_path=trail)
            log_decision("spawn_verify", workstream="ten", phase="verify", db_path=trail, evidence={
                "panel_id": "vp_a", "panel_lanes": [{"verify_diff_task_id": "d1", "verify_blackbox_task_id": "b1"},
                                                    "junk", {"verify_diff_task_id": None}]})
            res = _status(db, trail_db=trail)
            self.assertEqual((res["verified"], res["consensus"]), (True, "pass"))
            self.assertEqual(res["reason"], f"Panel vp_a passed with every expected lane at {SHA}.")

    def test_expected_panel_lane_ids(self):
        from factonio.trail import log_decision
        from factonio.verification.panel import expected_panel_lane_ids

        with isolated_hermes_home() as home:
            trail = home / "trail.db"
            lanes = [{"workstream": None}, {"workstream": "ten"}]
            self.assertIsNone(expected_panel_lane_ids("vp_a", lanes, db_path=trail))
            log_decision("spawn_verify", workstream="ten", phase="verify", evidence={"panel_id": "vp_a", "panel_lanes": []},
                         db_path=init_trail_store(trail))
            self.assertIsNone(expected_panel_lane_ids("vp_a", lanes, db_path=trail))
            log_decision("spawn_verify", workstream="ten", phase="verify", db_path=trail, evidence={
                "panel_id": "vp_a", "panel_lanes": [{"verify_diff_task_id": "d1", "verify_blackbox_task_id": "b1"}]})
            self.assertEqual(expected_panel_lane_ids("vp_a", lanes, db_path=trail), ["d1", "b1"])
            log_decision("not_spawn", workstream="ten", phase="verify", db_path=trail, evidence={
                "panel_id": "vp_a", "panel_lanes": [{"verify_diff_task_id": "zz"}]})
            self.assertEqual(expected_panel_lane_ids("vp_a", lanes, db_path=trail), ["d1", "b1"])
            self.assertIsNone(expected_panel_lane_ids("vp_a", [{"workstream": "zzz"}], db_path=trail))


GOOD_RECEIPT = {"ran": True, "ok": True, "scripts_ok": True, "scripts_run": 0}


def _mechanical_checks_row(trail: Path, *, diff_id: str = "d1", workstream: str = "ten", decision: str = "spawn_verify",
                 supersedes_id: Optional[str] = None, **over: Any) -> str:
    from factonio.trail import log_decision

    evidence = {"blackbox_mode": "mechanical_only", "verify_diff_task_id": diff_id,
                "verify_blackbox_task_id": None, "blackbox_card_id": None, "branch": "feat", "base_branch": "main",
                "head_sha": SHA, "mechanical_checks_receipt": dict(GOOD_RECEIPT), **over}
    return str(log_decision(decision, workstream=workstream, phase="verify", evidence=evidence,
                            db_path=init_trail_store(trail), supersedes_id=supersedes_id)["id"])


class TestMechanicalChecksReceiptHardening(unittest.TestCase):
    def test_valid_mechanical_checks_receipt(self):
        from factonio.verification.panel import valid_mechanical_checks_receipt

        self.assertTrue(valid_mechanical_checks_receipt(GOOD_RECEIPT))
        self.assertTrue(valid_mechanical_checks_receipt({"ran": True, "ok": True, "count": 0, "note": ""}))
        for bad in (None, [], "ok", {"ok": True}, {"ran": True}, {"ran": 1, "ok": True}, {"ran": True, "ok": 1},
                    {"ran": False, "ok": True}, {"ran": True, "ok": False}, {**GOOD_RECEIPT, "scripts_ok": False},
                    {**GOOD_RECEIPT, "repo_clean": None}, {**GOOD_RECEIPT, "note": "see holdout/s1.md"},
                    {**GOOD_RECEIPT, "holdout_count": 2}):
            self.assertFalse(valid_mechanical_checks_receipt(bad), bad)


class TestStrictMechanicalChecksFlagHardening(unittest.TestCase):
    MALFORMED = (0, 1, "yes", "true", [], {}, False, None)

    def test_mechanical_check_failed_flags(self):
        from factonio.foundation.vocabulary import MECHANICAL_CHECK_BOOL_FLAGS, LEGACY_MECHANICAL_CHECK_BOOL_FLAGS, mechanical_check_failed_flags

        self.assertEqual(MECHANICAL_CHECK_BOOL_FLAGS, frozenset({
            "ran", "ok", "harness_valid", "doctor_ok", "hooks_ok", "read_only_probes_ok", "formal_specs_in_sync"}))
        self.assertEqual(LEGACY_MECHANICAL_CHECK_BOOL_FLAGS, frozenset({"repo_clean"}))
        self.assertEqual(mechanical_check_failed_flags({flag: True for flag in MECHANICAL_CHECK_BOOL_FLAGS | LEGACY_MECHANICAL_CHECK_BOOL_FLAGS}),
                         [])
        self.assertEqual(mechanical_check_failed_flags({}), [])
        legacy = ["scripts_ok", "executable_holdouts_ok", *LEGACY_MECHANICAL_CHECK_BOOL_FLAGS]
        for value in self.MALFORMED:
            for flag in sorted(MECHANICAL_CHECK_BOOL_FLAGS) + legacy + ["custom_ok"]:
                self.assertEqual(mechanical_check_failed_flags({"ran": True, flag: value}), [flag], (flag, value))
        self.assertEqual(mechanical_check_failed_flags({"z_ok": 0, "repo_clean": "yes", "a_ok": [], "ran": True}),
                         ["a_ok", "repo_clean", "z_ok"])
        non_flags = {"scripts_run": 0, "scripts_passed": 1, "note": "", "okay": 0, "ok_count": 0, "_ok_": 0, 7: 0,
                     ("x_ok",): 0}
        self.assertEqual(mechanical_check_failed_flags(non_flags), [])

    def test_valid_mechanical_checks_receipt_requires_exact_true_flags(self):
        from factonio.verification.panel import valid_mechanical_checks_receipt

        self.assertTrue(valid_mechanical_checks_receipt({**GOOD_RECEIPT, "scripts_passed": 0, "custom_ok": True}))
        for value in self.MALFORMED:
            for flag in ("read_only_probes_ok", "doctor_ok", "hooks_ok", "formal_specs_in_sync", "scripts_ok", "repo_clean",
                         "harness_valid", "executable_holdouts_ok", "custom_ok", "ran", "ok"):
                self.assertFalse(valid_mechanical_checks_receipt({**GOOD_RECEIPT, flag: value}), (flag, value))
        self.assertFalse(valid_mechanical_checks_receipt({**GOOD_RECEIPT, "note": None}))
        self.assertFalse(valid_mechanical_checks_receipt({**GOOD_RECEIPT, "count": False}))

    def test_fast_path_mechanical_checks_reasons_name_every_failed_flag(self):
        from factonio.verification.formal import MECHANICAL_CHECKS_FLAGS, _mechanical_checks_reasons

        good = {**GOOD_RECEIPT, **dict.fromkeys(MECHANICAL_CHECKS_FLAGS, True)}
        self.assertEqual(_mechanical_checks_reasons({**good, "scripts_passed": 0}), [])
        self.assertEqual(_mechanical_checks_reasons({**good, "read_only_probes_ok": 1, "repo_clean": "yes", "note": None}),
                         ["Mechanical Checks sub-check(s) failed: note, read_only_probes_ok, repo_clean"])
        self.assertEqual(_mechanical_checks_reasons({**good, "scripts_ok": False, "count": False}),
                         ["Mechanical Checks sub-check(s) failed: count, scripts_ok"])
        for flag in MECHANICAL_CHECKS_FLAGS[2:]:  # a missing canonical flag fails closed, never passes by absence
            self.assertEqual(_mechanical_checks_reasons({k: v for k, v in good.items() if k != flag}),
                             [f"Mechanical Checks sub-check(s) failed: {flag}"], flag)
        self.assertEqual(_mechanical_checks_reasons(GOOD_RECEIPT), ["Mechanical Checks sub-check(s) failed: doctor_ok, "
                                                          "formal_specs_in_sync, harness_valid, hooks_ok, read_only_probes_ok"])
        self.assertEqual(_mechanical_checks_reasons({**good, "ok": 1}), ["Mechanical Checks did not run cleanly"])
        self.assertEqual(_mechanical_checks_reasons([True]), ["Mechanical Checks have not run"])


class TestMechanicalOnlyStatusHardening(unittest.TestCase):
    def _board(self, home: Path, cards: list[tuple[str, list[str], str, Optional[str]]]) -> Path:
        db = home / "kanban.db"
        tasks = [{"id": tid, "skills": skills, "status": status, "body": _local_body()} for tid, skills, status, _ in cards]
        _make_board(db, tasks, [(tid, {"verdict": v} if v else {}, "completed") for tid, _, _, v in cards])
        return db

    def _diff_only(self, home: Path) -> tuple[Path, Path]:
        return self._board(home, [("d1", DIFF, "done", "pass")]), home / "trail.db"

    def test_passing_row_stands_in_for_the_blackbox_card(self):
        with isolated_hermes_home() as home:
            db, trail = self._diff_only(home)
            plain = _status(db, trail_db=trail)
            self.assertEqual((plain["verified"], plain["consensus"]), (False, "pending"))
            self.assertNotIn("blackbox_mode", plain)
            _mechanical_checks_row(trail)
            res = _status(db, trail_db=trail, workstream="ten")
            self.assertEqual((res["verified"], res["mode"], res["consensus"], res["blackbox_mode"]),
                             (True, "standard", "pass", "mechanical_only"))
            self.assertEqual(res["reason"], f"verify-code and Mechanical Checks passed at {SHA}.")
            self.assertTrue(_status(db, trail_db=trail)["verified"])
            self.assertFalse(_status(db, trail_db=trail, workstream="other")["verified"])

    def test_rows_that_do_not_apply_are_ignored(self):
        for over in ({"decision": "spawn_other"}, {"blackbox_mode": "full"}, {"diff_id": "zz"},
                     {"workstream": "elsewhere"}):
            with self.subTest(over), isolated_hermes_home() as home:
                db, trail = self._diff_only(home)
                _mechanical_checks_row(trail, **over)
                res = _status(db, trail_db=trail, workstream="ten")
                self.assertEqual((res["verified"], res["consensus"]), (False, "pending"), over)
                self.assertNotIn("blackbox_mode", res)
                self.assertIn("missing a done explicit pass for verify-behavior", res["reason"])

    def test_mismatched_or_malformed_rows_fail_closed(self):
        for over in ({"branch": "other"}, {"base_branch": "dev"}, {"head_sha": SHA2}, {"verify_blackbox_task_id": "b9"},
                     {"blackbox_card_id": "b9"}, {"mechanical_checks_receipt": None}, {"mechanical_checks_receipt": {**GOOD_RECEIPT,
                                                                                                 "ok": False}}):
            with self.subTest(over), isolated_hermes_home() as home:
                db, trail = self._diff_only(home)
                _mechanical_checks_row(trail, **over)
                res = _status(db, trail_db=trail)
                self.assertEqual((res["verified"], res["consensus"], res["blackbox_mode"]),
                                 (False, "pending", "mechanical_only"), over)
                self.assertEqual(res["reason"], "Mechanical Checks receipt is missing, malformed, "
                                 "mismatched or not passing: the target cannot be verified without a Black-Box card.")

    def test_superseded_rows_and_unreadable_trail(self):
        with isolated_hermes_home() as home:
            db, trail = self._diff_only(home)
            prior = _mechanical_checks_row(trail)
            _mechanical_checks_row(trail, decision="correction", supersedes_id=prior)
            self.assertFalse(_status(db, trail_db=trail)["verified"])
        with isolated_hermes_home() as home:
            db, trail = self._diff_only(home)
            bad = _mechanical_checks_row(trail, mechanical_checks_receipt=None)
            _mechanical_checks_row(trail, supersedes_id=bad)
            self.assertTrue(_status(db, trail_db=trail)["verified"])
        with isolated_hermes_home() as home:
            db, trail = self._diff_only(home)
            trail.write_text("garbage", encoding="utf-8")
            self.assertEqual(_status(db, trail_db=trail)["consensus"], "pending")

    def test_mechanical_checks_never_overrides_blackbox_cards_or_incomplete_cards(self):
        with isolated_hermes_home() as home:
            db = self._board(home, [("d1", DIFF, "done", "pass"), ("b1", BB, "running", None)])
            _mechanical_checks_row(home / "trail.db")
            res = _status(db, trail_db=home / "trail.db")
            self.assertEqual((res["verified"], res["consensus"]), (False, "pending"))
            self.assertNotIn("blackbox_mode", res)
        with isolated_hermes_home() as home:
            db = self._board(home, [("d1", DIFF, "done", "pass"), ("b1", BB, "done", "reject")])
            _mechanical_checks_row(home / "trail.db")
            self.assertEqual(_status(db, trail_db=home / "trail.db")["consensus"], "reject")
        with isolated_hermes_home() as home:
            db = self._board(home, [("d1", DIFF, "running", None)])
            _mechanical_checks_row(home / "trail.db")
            res = _status(db, trail_db=home / "trail.db")
            self.assertEqual((res["verified"], res["blackbox_mode"]), (False, "mechanical_only"))
            self.assertEqual(res["reason"], "Local verification incomplete: missing a done explicit pass for verify-code.")
        with isolated_hermes_home() as home:
            db = self._board(home, [("d1", DIFF, "done", "pass"), ("d2", DIFF, "done", None)])
            _mechanical_checks_row(home / "trail.db")
            res = _status(db, trail_db=home / "trail.db")
            self.assertEqual(res["reason"], "Local verification incomplete: a card is not done with an explicit pass.")

    def test_standard_pair_ignores_extra_done_card_without_verdict(self):
        with isolated_hermes_home() as home:
            res = _status(self._board(home, [("d1", DIFF, "done", "pass"), ("b1", BB, "done", "pass"),
                                              ("d2", DIFF, "done", None)]))
            self.assertEqual((res["verified"], res["consensus"]), (False, "pending"))
            self.assertNotIn("blackbox_mode", res)


class TestOverlapRebasePolicyVocabularyHardening(unittest.TestCase):
    def test_pinned_overlap_rebase_policies_merge_methods_and_repo_opt_ins(self):
        from factonio.foundation import validators, vocabulary

        self.assertEqual(vocabulary.OVERLAP_REBASE_POLICIES, ("strict", "conflicts_only"))  # tuple equality pins type
        self.assertEqual(vocabulary.MERGE_METHODS, ("squash", "merge", "rebase"))
        self.assertEqual((vocabulary.REPO_OPT_IN_FIELDS, vocabulary.OPT_IN_STATES, vocabulary.OPT_IN_DEFAULT),
                         (("o11y_check", "flag_audit"), ("off", "on"), "off"))
        for raw, norm in ((" ON ", "on"), ("oFF", "off"), ("on", "on")):
            self.assertEqual(validators.validate_opt_in(raw, source="x"), norm)
        for bad in (None, True, 1, "", "inherit", "default", "o n", "on\x00", "Off\t", "\ton\n", "\x85on", ["on"]):
            with self.assertRaisesRegex(ValueError, rf"^flag_audit must be one of off, on; got {re.escape(repr(bad))}$"):
                validators.validate_opt_in(bad, source="flag_audit")
        self.assertEqual([list(validators.effective_opt_ins(e).items()) for e in (None, {"flag_audit": "x", "o11y_check": " On "})],
                         [[("o11y_check", "off"), ("flag_audit", "off")], [("o11y_check", "on"), ("flag_audit", "off")]])


class TestQuintVocabularyHardening(unittest.TestCase):
    def test_pinned_quint_constants(self):
        from factonio.foundation import vocabulary

        self.assertEqual(vocabulary.QUINT_PACKAGE, "@informalsystems/quint@0.35.0")
        self.assertEqual(vocabulary.QUINT_BACKEND, "typescript")
        self.assertEqual(vocabulary.QUINT_RUN_COMMAND, "npx --yes @informalsystems/quint@0.35.0 run --backend typescript")
        self.assertEqual((vocabulary.BEHAVIOR_CHECK_MODE_FULL, vocabulary.BEHAVIOR_CHECK_MODE_MECHANICAL_ONLY),
                         ("full", "mechanical_only"))

    def test_historical_names_and_presence_checked_lookup(self):
        from factonio.foundation import vocabulary

        self.assertEqual(vocabulary.MECHANICAL_VERIFY_DECISIONS, ("mechanical_verify", "deterministic_verify"))
        self.assertEqual(vocabulary.BEHAVIOR_CHECK_MODES_MECHANICAL_ONLY, ("mechanical_only", "layer_a_deterministic"))
        pick = vocabulary.canonical_or_legacy
        self.assertIsNone(pick({"new": None, "old": 1}, "new", "old", 2))
        self.assertEqual((pick({"new": 0, "old": 1}, "new", "old"), pick({"old": 1}, "new", "old", 2)), (0, 1))
        self.assertEqual((pick({"old": None}, "new", "old", 2), pick({}, "new", "old", 2), pick({}, "new", "old")),
                         (None, 2, None))


class TestGlossaryAliasHardening(unittest.TestCase):
    """Glossary read-compat aliases (`vocabulary`), `validate_unit_slug` and canonical evidence keys."""

    def test_phase_normalizers_exact_outputs_and_rejections(self):
        from factonio.foundation import vocabulary as v

        self.assertEqual(v.normalize_phase("implement"), "build")
        self.assertEqual(v.normalize_phase(" Verify "), "verify")
        self.assertEqual(v.normalize_card_phase("code_check"), "verify-code")
        self.assertEqual(v.normalize_card_phase("Behavior-Check"), "verify-behavior")
        self.assertEqual(v.normalize_card_phase("verify-diff"), "verify-code")
        self.assertEqual(v.normalize_card_phase("design"), "design")
        self.assertEqual(v.normalize_trail_phase("implement"), "build")
        self.assertEqual(v.normalize_trail_phase("retro"), "retro")
        self.assertEqual(v.normalize_verify_subphase_keys("verify-diff")[0], "verify_code")
        self.assertEqual(v.normalize_verify_subphase_keys("verify_blackbox")[-1], "verify-blackbox")
        for fn in (v.normalize_phase, v.normalize_card_phase, v.normalize_trail_phase, v.normalize_verify_subphase_keys,
                   v.trail_phase_filter_values, v.canonical_glossary_phase):
            with self.assertRaisesRegex(ValueError, "must be a string; got NoneType"):
                fn(None)
        for fn, bad in ((v.normalize_phase, "verify-code"), (v.normalize_card_phase, "verify"),
                        (v.normalize_trail_phase, "verify-code"), (v.normalize_verify_subphase_keys, "verify")):
            with self.assertRaises(ValueError):
                fn(bad)

    def test_filter_values_and_canonical_names(self):
        from factonio.foundation import vocabulary as v

        self.assertEqual(v.trail_phase_filter_values(" BUILD "), ("build", "implement"))
        self.assertEqual(v.trail_phase_filter_values("verify-blackbox"), ("verify-behavior", "verify-blackbox"))
        self.assertEqual(v.trail_phase_filter_values(" Gate "), ("Gate",))
        self.assertEqual(v.canonical_glossary_phase(" Implement "), "build")
        self.assertEqual(v.canonical_glossary_phase("Define"), "Define")

    def test_validate_unit_slug_boundaries(self):
        from factonio.foundation.validators import validate_unit_slug

        self.assertEqual(validate_unit_slug("A1-b"), "a1-b")
        self.assertEqual(validate_unit_slug("z" * 64), "z" * 64)
        for bad in (" unit-1 ", " a1-b", "a1-b ", "\u00a0unit", "unit\u2000", "z" * 65, "-a", "a-", "a\tb", "a\x1bb", "holdout", "hold_out-x", "", None, 1):
            with self.assertRaises(ValueError, msg=repr(bad)):
                validate_unit_slug(bad)
        with self.assertRaisesRegex(ValueError, "^slug must not contain control"):
            validate_unit_slug("a\nb", field="slug")
        with self.assertRaisesRegex(ValueError, "^slug must be a lowercase kebab-case"):
            validate_unit_slug("a b", field="slug")

    def test_parse_unit_slug_and_lane_units(self):
        from factonio.verification.panel import panel_lane, parse_unit_slug, summarize_panel

        self.assertEqual(parse_unit_slug("x\n- Unit: `u-1`\ny"), "u-1")
        self.assertEqual(parse_unit_slug("- Unit: u-1"), "u-1")
        self.assertEqual(parse_unit_slug("- Unit: `u-1`\n- Unit: u-1"), "u-1")
        for body in (None, "", "- Unit: `u-1`\n- Unit: u-2", "- Unit: `bad slug`", "- Unit: `holdout`", "- Unit: x y"):
            self.assertIsNone(parse_unit_slug(body), repr(body))
        tag = {"vendor": "openai", "model": "m"}
        lane = panel_lane({"id": "a", "title": "[verify:diff] x", "status": "done", "body": "- Unit: `u`"}, [], tag)
        self.assertEqual(lane["unit"], "u")
        self.assertEqual(summarize_panel("vp_x", [{**lane, "unit": None}, {**lane, "unit": "w"}])["unit"], "w")
        self.assertIsNone(summarize_panel("vp_x", [{**lane, "unit": None}])["unit"])

    def test_canonical_classification(self):
        from factonio.verification.panel import classify_phase

        self.assertEqual(classify_phase({"skills": ["factonio:verify-code"]}), "verify-code")
        self.assertEqual(classify_phase({"skills": ["factonio:verify-behavior"]}), "verify-behavior")
        self.assertEqual(classify_phase({"skills": ["factonio:build"]}), "build")
        self.assertEqual(classify_phase({"title": "[verify:code] x"}), "verify-code")
        self.assertEqual(classify_phase({"title": "[verify:behavior] x"}), "verify-behavior")
        self.assertEqual(classify_phase({"title": "[build] x"}), "build")

    def test_canonical_evidence_keys(self):
        from factonio.verification import panel as ver

        ok = {"branch": "b", "base_branch": "m", "head_sha": SHA}
        self.assertTrue(ver._mechanical_checks_row_matches(ok, branch="b", base_branch="m", sha=SHA))
        self.assertTrue(ver._mechanical_checks_row_matches({**ok, "behavior_card_id": None}, branch="b", base_branch="m", sha=SHA))
        for key in ("verify_behavior_task_id", "behavior_card_id", "verify_blackbox_task_id", "blackbox_card_id"):
            self.assertFalse(ver._mechanical_checks_row_matches({**ok, key: ""}, branch="b", base_branch="m", sha=SHA), key)
        self.assertFalse(ver._mechanical_checks_row_matches(ok, branch="b", base_branch="m", sha=SHA2))
        self.assertEqual(ver._evidence_id({"a": None, "b": 0}, ("a", "b")), 0)
        self.assertEqual(ver._evidence_id({"a": "x", "b": "y"}, ("a", "b")), "x")
        self.assertIsNone(ver._evidence_id({}, ("a",)))
        rows = [{"decision": "spawn_verify", "evidence": {"panel_id": "vp_1", "panel_lanes": [
            {"verify_code_task_id": "c", "verify_diff_task_id": "c", "verify_behavior_task_id": "b"}, "junk"]}}]
        from unittest import mock

        with mock.patch.object(ver, "query_decisions_by_name_safe", return_value=rows):
            self.assertEqual(ver.expected_panel_lane_ids("vp_1", []), ["c", "b"])

    def test_spawn_verify_rows_dispatches_unwindowed_or_to_the_patched_seam(self):
        from unittest import mock

        from factonio.verification import panel as ver

        trail_db = Path("/nonexistent/trail.db")
        with mock.patch.object(ver, "query_decisions_by_name_safe", return_value=["r"]) as by_name, \
                mock.patch.object(ver, "query_decisions_safe") as safe:
            self.assertEqual(ver._spawn_verify_rows("", trail_db), ["r"])
            by_name.assert_called_once_with("spawn_verify", workstream=None, phase="verify", include_superseded=None,
                                            db_path=trail_db)
            ver._spawn_verify_rows("w", None, include_superseded=False)
            by_name.assert_called_with("spawn_verify", workstream="w", phase="verify", include_superseded=False,
                                       db_path=None)
            safe.assert_not_called()
        seam = mock.Mock(return_value=["s"])
        with mock.patch.object(ver, "query_decisions", seam), \
                mock.patch.object(ver, "query_decisions_by_name_safe") as by_name:
            self.assertEqual(ver._spawn_verify_rows("", trail_db, include_superseded=False), ["s"])
            seam.assert_called_once_with(workstream=None, phase="verify", limit=500, db_path=trail_db,
                                         include_superseded=False)
            ver._spawn_verify_rows("w", None)
            seam.assert_called_with(workstream="w", phase="verify", limit=500, db_path=None, include_superseded=None)
            by_name.assert_not_called()
        mech = {"blackbox_mode": "mechanical_only", "verify_code_task_id": "d1", "branch": "b", "base_branch": "m",
                "head_sha": SHA, "mechanical_checks_receipt": GOOD_RECEIPT}
        with mock.patch.object(ver, "_spawn_verify_rows", return_value=[{"decision": "spawn_verify", "evidence": mech}]) as rows:
            self.assertEqual(ver._mechanical_only_status([{"task_id": "d1", "phase": "verify-code"}], branch="b",
                                                         base_branch="m", sha=SHA, workstream="w", trail_db=trail_db),
                             "pass")
            rows.assert_called_once_with("w", trail_db, include_superseded=False)
            self.assertIsNone(ver.expected_panel_lane_ids("vp_1", [{"workstream": None}, {"workstream": "x"}],
                                                          db_path=trail_db))
            rows.assert_called_with("x", trail_db)
        lanes = {"panel_id": "vp_1", "panel_lanes": [{"verify_code_task_id": "c"}]}
        with mock.patch.object(ver, "query_decisions", return_value=[{"decision": "note", "evidence": lanes}]):
            self.assertIsNone(ver.expected_panel_lane_ids("vp_1", []))


class TestUnitRetryClosureHardening(unittest.TestCase):
    def _card(self, cid: str, *, unit: Optional[str] = None, status: str = "done", skill: str = "factonio:implement",
              workstream: str = "t", pr: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        card: dict[str, Any] = {"id": cid, "status": status, "workstream": workstream, "skills": [skill],
                                "body": f"- Unit: `{unit}`" if unit else ""}
        if pr is not None:
            card["pr"] = pr
        return card

    def test_summarize_unit_retries_exact_counts(self):
        from factonio.verification.panel import summarize_unit_retries

        tasks = [self._card("a", unit="u"), self._card("b", unit="u"), self._card("c", unit="u", status="cancelled"),
                 self._card("d", unit="u", status="Cancelled"), self._card("e", skill="factonio:verify-diff", unit="u")]
        runs = {"a": [{}, {}, {}], "c": [{}], "e": [{}, {}]}
        out = summarize_unit_retries(tasks, runs, max_retries=2)
        u = out["by_unit"]["u"]
        self.assertEqual(u["card_ids"], ["a", "b", "c"])
        self.assertEqual((u["card_count"], u["run_count"], u["executions"], u["retries"]), (3, 4, 5, 4))
        self.assertEqual((u["max_retries"], u["retries_remaining"], u["budget_exhausted"]), (2, 0, True))
        self.assertEqual((u["workstream"], u["unit"]), ("t", "u"))
        self.assertEqual(out["by_card"], {"a": 2, "b": 0, "c": 0, "e": 1})
        self.assertEqual((out["units_total"], out["units_with_retries"], out["total_retries"], out["total_executions"]),
                         (1, 1, 4, 5))
        one = summarize_unit_retries([self._card("a", unit="u")], {"a": [{}]}, max_retries=1)["by_unit"]["u"]
        self.assertEqual((one["executions"], one["retries"], one["retries_remaining"], one["budget_exhausted"]),
                         (1, 0, 1, False))
        self.assertEqual(summarize_unit_retries([self._card("a", unit="u")], {}, max_retries=1)["units_with_retries"], 0)
        edge = summarize_unit_retries([self._card("a", unit="u")], {"a": [{}, {}, {}]}, max_retries=2)["by_unit"]["u"]
        self.assertEqual((edge["retries"], edge["retries_remaining"], edge["budget_exhausted"]), (2, 0, True))
        multi = summarize_unit_retries([self._card("a", unit="u"), self._card("b", unit="u", workstream="t2")], {})
        self.assertEqual(sorted(multi["by_unit"]), [("t", "u"), ("t2", "u")])
        self.assertIsNone(summarize_unit_retries([], {}, max_retries=0)["max_retries"])
        self.assertEqual(summarize_unit_retries([{"id": None}, "x", {"id": "z", "runs": 1}], {"z": ({},)})["by_card"], {"z": 0})

    def test_check_unit_retry_budget_boundaries(self):
        from factonio.verification.panel import check_unit_retry_budget as check

        self.assertEqual(check(None, 0), (True, ""))
        self.assertEqual(check({"executions": 0}, 0), (True, ""))
        self.assertEqual(check({"executions": 2}, 2), (True, ""))
        self.assertEqual(check({"executions": 1}, 1), (True, ""))
        self.assertFalse(check({"executions": 2}, 1)[0])
        self.assertFalse(check({"executions": 1}, 0)[0])
        self.assertFalse(check({"executions": -1}, 5)[0])
        self.assertFalse(check({"executions": False}, 5)[0])
        self.assertFalse(check("x", 5)[0])  # type: ignore[arg-type]
        self.assertEqual(check({"executions": 3}, 2)[1],
                         "Retry budget exhausted: 2 of 2 retries used; another Build would be retry 3.")

    def test_classify_phase_from_card(self):
        from factonio.verification.panel import classify_phase_from_card as cls

        self.assertEqual(cls({"phase": "implement"}), "build")
        self.assertEqual(cls({"phase": "other", "title": "[define] x"}), "define")
        self.assertEqual(cls({"phase": 3, "skills": ["factonio:build"]}), "build")
        self.assertEqual(cls({"title": "x"}), "other")

    def test_workstream_closure_boundaries(self):
        from factonio.verification.panel import evaluate_workstream_closure as close

        pr = {"repo": "A/B", "number": 1}
        done = self._card("a", pr=pr)
        self.assertEqual(close("feature", [done], [{"repo": "a/b", "number": 1}]),
                         {"closed": True, "reason": "all_units_merged", "units_total": 1, "merged_units": 1,
                          "active_cards": 0})
        self.assertTrue(close("feature", [done], [{"repo": None, "number": 1}])["closed"])
        self.assertTrue(close("feature", [done], [{"number": 1}])["closed"])
        for bad in (False, 0, 123, {}, [], "", "   "):
            with self.subTest(repo=bad):
                res = close("feature", [done], [{"repo": bad, "number": 1}])
                self.assertEqual((res["closed"], res["merged_units"]), (False, 0))
        self.assertFalse(close("feature", [done], [{"repo": "a/b", "number": 2}])["closed"])
        self.assertFalse(close("feature", [done], [{"repo": "a/c", "number": 1}])["closed"])
        self.assertFalse(close("feature", [done, self._card("b", status="todo")], [pr])["closed"])
        self.assertEqual(close("feature", [self._card("b", status="cancelled", pr=pr)], [pr])["units_total"], 0)
        self.assertEqual(close("feature", [self._card("b", status="archived", pr=pr), done], [pr])["units_total"], 1)
        two = [self._card("x", unit="u", pr=pr), self._card("y", unit="u"), self._card("z", pr={"repo": "a/b", "number": 1})]
        res = close("feature", two, [pr])
        self.assertEqual((res["units_total"], res["merged_units"], res["closed"]), (2, 2, True))
        nopr = close("feature", [done, self._card("n"), self._card("m")], [pr])
        self.assertEqual((nopr["units_total"], nopr["merged_units"], nopr["closed"]), (3, 1, False))
        self.assertEqual(close("feature", [{**done, "pr": {"repo": "a/b", "number": 0}}], [pr])["merged_units"], 0)
        self.assertEqual(close("feature", [{**done, "pr": {"number": 1}}], [{"repo": None, "number": 1}])["merged_units"], 1)
        self.assertEqual(close("feature", [{**done, "unit": "Bad Slug", "pr": pr},
                                           {"id": "q", "status": "done", "phase": "build", "unit": 5}],
                               [pr])["units_total"], 2)
        defines = [self._card("d", skill="factonio:define")]
        self.assertFalse(close("investigate", defines, [])["closed"])
        self.assertTrue(close("investigate", [*defines, self._card("e", skill="factonio:define", status="archived")], [],
                              report_exists=True)["closed"])
        self.assertEqual(close("investigate", defines, [], report_exists=True)["reason"], "investigation_complete")
        self.assertFalse(close("investigate", defines, [], report_exists=False)["closed"])
        self.assertFalse(close("investigate", [self._card("d", skill="factonio:define", status="blocked")], [],
                               report_exists=True)["closed"])
        self.assertFalse(close("investigate", [self._card("d", skill="factonio:define", status="cancelled")], [],
                               report_exists=True)["closed"])
        self.assertFalse(close("investigate", [*defines, self._card("i", status="running")], [],
                               report_exists=True)["closed"])
        self.assertEqual(close("investigate", [*defines, done], [], report_exists=True)["units_total"], 0)

    def test_validator_diagnostics_scrub_holdout_references(self):
        from factonio.foundation import validators
        from factonio.foundation.vocabulary import contains_holdout_reference

        deep: Any = "x"
        for _ in range(9):
            deep = [deep]
        for bad in ("hol\tdout/secret", "hol\x00dout/secret", b"hol\tdout/secret", ["hol\tdout/secret"], {"hol\tdout/x": 1}, {"k": "hol\x00dout"}, deep):
            for fn in (validators.validate_full_sha, validators.validate_pr_number, validators.validate_retry_limit):
                with self.assertRaises(ValueError) as ctx:
                    fn(bad)
                self.assertIn("<redacted>", str(ctx.exception))
                self.assertFalse(contains_holdout_reference(str(ctx.exception)))
        for bad_branch in ("-holdout/x", "a..holdout", "holdout x", "hold\tout/x", "hol\x00dout/x", ["hold\tout/x"]):
            with self.assertRaises(ValueError) as ctx:
                validators.validate_default_branch(bad_branch)
            self.assertIn("<redacted>", str(ctx.exception))
            self.assertFalse(contains_holdout_reference(str(ctx.exception)))
        with self.assertRaises(ValueError) as ctx:
            validators.validate_retry_limit({"clean": [1, b"ok"]})
        self.assertIn("'clean'", str(ctx.exception))


class TestCacheEnvAndRegenerableDirsHardening(unittest.TestCase):
    def test_cache_env_key_blocks_names_prefixes_suffixes_and_secret_markers(self):
        from factonio.foundation import validators as v

        for ok in ("PIP_CACHE_DIR", "A", "A" * 64, "X1_", "CARGO_TARGET_DIR", "SCCACHE_DIR", "CARGO_HOME", "RUSTC_DIR",
                   "RUSTDOC_DIR", "WRAPPER_DIR", "LINKER_CACHE", "XRUNNER"):
            self.assertEqual(v.validate_cache_env_key(ok), ok)
        bad = (None, 1, "", "a", "1A", "A" * 65, "A-B", "PATH", "CC", "HOME", "LD_PRELOAD", "AWS_REGION", "GIT_DIR",
               "JAVA_OPTS", "X_FLAGS", "MY_KEY", "TOKEN_FILE", "PASSWORDLESS_DIR", "MY_SECRETS_DIR", "CREDENTIALS_PATH",
               "HOLDOUT_CACHE", "RUSTC", "RUSTDOC", "CARGO_BUILD_RUSTC", "CARGO_BUILD_RUSTDOC", "RUSTC_WRAPPER",
               "RUSTC_WORKSPACE_WRAPPER", "X_LINKER", "CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUNNER")
        for value in bad:
            with self.subTest(value=value), self.assertRaises(ValueError):
                v.validate_cache_env_key(value)
        with self.assertRaisesRegex(ValueError, "^cache_env key 'PATH' is a blocked environment variable$"):
            v.validate_cache_env_key("PATH")
        with self.assertRaisesRegex(ValueError, "^cache_env key must not contain Information Barrier references$"):
            v.validate_cache_env_key("HOLDOUT_CACHE")

    def test_cache_env_templates_are_cache_dir_relative(self):
        from factonio.foundation import validators as v

        seg = "a" * 128
        for ok in ("{cache_dir}", "{cache_dir}/pip", "{cache_dir}/a/.b_c-d", f"{{cache_dir}}/{seg}/{'b' * 127}"):
            self.assertEqual(v.validate_cache_env_template(ok), ok)
        bad = (None, 1, "", "{cache}/x", "{cache_dir}x", "{cache_dir}/", "{cache_dir}//x", "{cache_dir}/./x",
               "{cache_dir}/../x", "{cache_dir}/x/..", "{cache_dir}/a b", "{cache_dir}/a\\b", "{cache_dir}/{x}",
               "{cache_dir}/$HOME", "{cache_dir}/holdout", "/tmp/x", f"{{cache_dir}}/{seg}/{'b' * 128}", f"{{cache_dir}}/{'a' * 129}")
        for value in bad:
            with self.subTest(value=value), self.assertRaises(ValueError):
                v.validate_cache_env_template(value)

    def test_cache_env_mapping_bounds_and_copy(self):
        from types import MappingProxyType

        from factonio.foundation import validators as v

        env = {f"K{i}": "{cache_dir}" for i in range(v.MAX_CACHE_ENV_ENTRIES)}
        self.assertEqual(list(v.validate_cache_env(MappingProxyType(env))), list(env))
        self.assertIsNot(v.validate_cache_env(env), env)
        for bad in (None, [], "x", env | {"K99": "{cache_dir}"}, {"PATH": "{cache_dir}"}, {"OK": "x"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                v.validate_cache_env(bad)
        with self.assertRaisesRegex(ValueError, "^cache_env.OK value must be"):
            v.validate_cache_env({"OK": "x"})

    def test_regenerable_dirs_are_normalized_and_never_protected(self):
        from factonio.foundation import validators as v
        from factonio.foundation.vocabulary import contains_holdout_reference

        for ok in ("build", "vendor/bundle", ".gradle", ".github", "a" * 128 + "/" + "b" * 127):
            self.assertEqual(v.validate_regenerable_dir(ok), ok)
        bad = (None, "", ".", "..", "/abs", "a/", "a//b", "a/./b", "a/../b", "a\\b", "a b", "*.egg", ".git", ".factonio",
               "a/.git", "x/.factonio/y", "holdout/cases", "a/Holdout", "a" * 128 + "/" + "b" * 128)
        for value in bad:
            with self.subTest(value=value), self.assertRaises(ValueError) as ctx:
                v.validate_regenerable_dir(value)
            self.assertFalse(contains_holdout_reference(str(ctx.exception)))
        dirs = [f"d{i}" for i in range(v.MAX_REGENERABLE_DIRS)]
        self.assertEqual(v.validate_regenerable_dirs(dirs), dirs)
        self.assertIsNot(v.validate_regenerable_dirs(dirs), dirs)
        for bad_list in (None, ("a",), "a", dirs + ["x"], ["a", "a"], ["a", ".git"]):
            with self.subTest(bad=bad_list), self.assertRaises(ValueError):
                v.validate_regenerable_dirs(bad_list)


class TestStackPackRegistryHardening(unittest.TestCase):
    def _pack(self, pack_id: str = "jvm") -> Any:
        from factonio.foundation.registries import STACK_PACK_REGISTRY

        return STACK_PACK_REGISTRY.get(pack_id)

    def test_register_once_returns_an_equal_record_and_refuses_a_different_one(self):
        import dataclasses

        from factonio.foundation.registries import Registry

        reg: Registry[Any] = Registry("stack_pack", id_re=re.compile(r"[a-z_]+"))
        first = reg.register_once("js_ts", self._pack("js_ts"))
        self.assertIs(reg.register_once("js_ts", dataclasses.replace(first)), first)
        with self.assertRaisesRegex(ValueError, "^conflicting stack_pack adapter for id 'js_ts'"):
            reg.register_once("js_ts", dataclasses.replace(first, label="JS"))
        self.assertEqual(reg.id_re.pattern, "[a-z_]+")
        with self.assertRaisesRegex(ValueError, r"^stack_pack adapter id must match \[a-z_\]\+; got 'a1'$"):
            reg.register("a1", first)

    def test_validate_stack_pack_accepts_every_builtin_pack(self):
        from factonio.foundation.registries import STACK_PACK_REGISTRY, validate_stack_pack

        for _, pack in STACK_PACK_REGISTRY.items():
            self.assertIs(validate_stack_pack(pack), pack)
        self.assertIsNone(self._pack("generic").mutation_template)

    def test_validate_stack_pack_rejects_each_malformed_field(self):
        import dataclasses

        from factonio.foundation.ports import StackHookDefault
        from factonio.foundation.registries import validate_stack_pack

        pack = self._pack()
        hook = pack.default_hooks[0]

        def with_hook(**changes: Any) -> Any:
            return dataclasses.replace(pack, default_hooks=(dataclasses.replace(hook, **changes),))

        bad = [
            "jvm", dataclasses.replace(pack, id=1), dataclasses.replace(pack, id="Jvm"),
            dataclasses.replace(pack, label=""), dataclasses.replace(pack, label=" x"),
            dataclasses.replace(pack, label="a\nb"), dataclasses.replace(pack, label="x" * 513),
            dataclasses.replace(pack, label=1), dataclasses.replace(pack, stack_tokens=["jvm"]),
            dataclasses.replace(pack, stack_tokens=(1,)), dataclasses.replace(pack, stack_tokens=("J",)),
            dataclasses.replace(pack, stack_tokens=("a", "a")), dataclasses.replace(pack, manifests=("a/b",)),
            dataclasses.replace(pack, manifests=("*.",)), dataclasses.replace(pack, default_hooks=[hook]),
            dataclasses.replace(pack, default_hooks=(hook, hook)), dataclasses.replace(pack, default_hooks=()),
            dataclasses.replace(pack, optional_hooks=1), dataclasses.replace(pack, default_hooks=("x",)),
            with_hook(name=1), with_hook(name="Lint"), with_hook(kind="lint"), with_hook(command=""),
            with_hook(description=""), with_hook(command="a\nb"), with_hook(category="tools"), with_hook(capability=1),
            with_hook(capability="-x"), with_hook(optional=False), with_hook(optional=1),
            dataclasses.replace(pack, cache_env={"PATH": "{cache_dir}"}),
            dataclasses.replace(pack, regenerable_dirs=["target"]), dataclasses.replace(pack, regenerable_dirs=(".git",)),
            dataclasses.replace(pack, mutation_template=""), dataclasses.replace(pack, mutation_template=1),
            dataclasses.replace(self._pack("generic"), optional_hooks=True),
        ]
        for item in bad:
            with self.subTest(item=item), self.assertRaises(ValueError):
                validate_stack_pack(item)
        longest = dataclasses.replace(pack, label="x" * 512, mutation_template=None,
                                      default_hooks=(StackHookDefault("a", "custom", "c", "mutation_tools", "0", "d"),))
        self.assertIs(validate_stack_pack(longest), longest)

    def test_stack_pack_slotted_cache_env_is_a_distinct_subset_merged_minus_opt_outs(self):
        import dataclasses
        from unittest import mock

        from factonio.foundation.registries import STACK_PACK_REGISTRY, merge_stack_pack_metadata, validate_stack_pack

        js, npm, yarn = self._pack("js_ts"), "NPM_CONFIG_CACHE", "YARN_CACHE_FOLDER"
        for bad in ([npm], ("GRADLE_USER_HOME",), (npm, npm), (1,), ((npm,),), (npm, "PIP_CACHE_DIR")):
            with self.subTest(bad=bad), self.assertRaisesRegex(
                    ValueError, r"^stack pack 'js_ts' slotted_cache_env must be a tuple of distinct cache_env names$"):
                validate_stack_pack(dataclasses.replace(js, slotted_cache_env=bad))
        both = dataclasses.replace(js, slotted_cache_env=(yarn, npm))
        for ok in ((), (npm,), both):
            item = ok if ok is both else dataclasses.replace(js, slotted_cache_env=ok)
            self.assertIs(validate_stack_pack(item), item)
        with mock.patch.dict(STACK_PACK_REGISTRY._items, {"js_ts": both}):
            self.assertEqual(merge_stack_pack_metadata(["go", "js_ts"], {})["slotted_cache_env"], [npm, yarn])
            self.assertEqual(merge_stack_pack_metadata(["js_ts"], {"cache_env": {yarn: None}})["slotted_cache_env"],
                             [npm])
        mine = {"cache_env": {npm: "{cache_dir}/n"}}
        self.assertEqual(merge_stack_pack_metadata(["js_ts"], mine)["slotted_cache_env"], [npm])
        self.assertEqual(merge_stack_pack_metadata(["go"], mine)["slotted_cache_env"], [])

    def test_merge_stack_pack_metadata_validates_present_manifest_keys(self):
        from factonio.foundation.registries import merge_stack_pack_metadata

        go = merge_stack_pack_metadata(["go"], {})
        self.assertEqual(go, {"cache_env": {"GOCACHE": "{cache_dir}/go-build", "GOMODCACHE": "{cache_dir}/go-mod"},
                              "slotted_cache_env": [], "regenerable_dirs": ["vendor"]})
        both = merge_stack_pack_metadata(["go"], {"cache_env": {"GOCACHE": "{cache_dir}/g"}, "regenerable_dirs": ["z", "a"]})
        self.assertEqual(both, {"cache_env": {"GOCACHE": "{cache_dir}/g", "GOMODCACHE": "{cache_dir}/go-mod"},
                                "slotted_cache_env": [], "regenerable_dirs": ["a", "vendor", "z"]})
        for bad in ({"cache_env": None}, {"regenerable_dirs": None}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                merge_stack_pack_metadata(["go"], bad)

    def test_manifest_cache_env_opt_outs_are_exactly_the_null_entries(self):
        from factonio.foundation.registries import manifest_cache_env_opt_outs

        for empty in (None, {}, {"schema_version": 3}, {"cache_env": {}}, {"cache_env": {"A_DIR": "{cache_dir}/a"}}):
            with self.subTest(empty=empty):
                self.assertEqual(manifest_cache_env_opt_outs(empty), frozenset())
        mixed = {"cache_env": {"GOCACHE": None, "A_DIR": "{cache_dir}/a", "UNSET_DIR": None}}
        self.assertEqual(manifest_cache_env_opt_outs(mixed), frozenset({"GOCACHE", "UNSET_DIR"}))
        for bad in ({"cache_env": None}, {"cache_env": {"GOCACHE": 0}}, {"cache_env": {"PATH": None}}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                manifest_cache_env_opt_outs(bad)


class TestEnvRunnerFoundationHardening(unittest.TestCase):
    def test_runner_path_tool_and_container_validators(self):
        from factonio.foundation import validators as v

        self.assertEqual(v.validate_runner_rel_path("a/.mise.toml"), "a/.mise.toml")
        self.assertEqual(v.validate_runner_rel_path("x.yml", allowed_suffixes=(".json", ".yml")), "x.yml")
        for bad, suffixes in ((None, ()), ("", ()), ("/a", ()), ("a/../b", ()), ("a/.factonio/x", ()),
                              ("holdout/x", ()), ("x.jsonc", (".json",))):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "^f "):
                v.validate_runner_rel_path(bad, "f", allowed_suffixes=suffixes)
        with self.assertRaisesRegex(ValueError, r"^p '\.git/c' must not name \.git or \.factonio$"):
            v.validate_runner_rel_path(".git/c", "p")
        with self.assertRaisesRegex(ValueError, r"^p must end with \.json or \.yml; got 'a\.txt'$"):
            v.validate_runner_rel_path("a.txt", "p", allowed_suffixes=(".json", ".yml"))
        for ok in ("python@3.12", "npm:prettier@3.3.3", "a@b", "A" * 64 + "@" + "1" * 64):
            self.assertEqual(v.validate_mise_tool_spec(ok), ok)
        for bad in (None, 1, "a", "a@", "@1", "-a@1", "a@-1", "a@1 b", "a" * 65 + "@1", "a@" + "1" * 65, "holdout@1"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "^t entry must be a 'name@version'"):
                v.validate_mise_tool_spec(bad, "t")
        for ok in ("/w", "/workspaces/a.b"):
            self.assertEqual(v.validate_container_abs_path(ok), ok)
        for bad in (None, "", "/", "w", "/w/", "//w", "/w/../x", "/w x", "/holdout", "/" + "a" * 300):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "^c must be a normalized absolute"):
                v.validate_container_abs_path(bad, "c")

    def test_env_runner_config_freezes_options_and_thaws_canonically(self):
        from factonio.foundation.ports import EnvCommandResult, EnvRunnerConfig

        cfg = EnvRunnerConfig("mise", {"tools": ("a@1",), "m": {"k": ("x",)}})
        self.assertEqual(cfg.to_dict(), {"runner": "mise", "tools": ["a@1"], "m": {"k": ["x"]}})
        self.assertIs(type(cfg.to_dict()["m"]), dict)
        self.assertEqual(type(cfg.options).__name__, "mappingproxy")
        self.assertEqual((EnvRunnerConfig("host").to_dict(), hash(EnvRunnerConfig("host"))),
                         ({"runner": "host"}, hash(EnvRunnerConfig("host"))))
        for args in (("",), (1,), ("h", []), ("h", {"runner": "x"})):
            with self.subTest(args=args), self.assertRaises(ValueError):
                EnvRunnerConfig(*args)
        result = EnvCommandResult(["a"], 0, True, False, 0.5, "o", "e", "s1", "s2")
        self.assertEqual(result.command, ("a",))
        self.assertEqual(result.to_dict(), {"command": ["a"], "exit_code": 0, "ok": True, "timed_out": False,
                                            "duration_s": 0.5, "stdout": "o", "stderr": "e", "stdout_sha256": "s1",
                                            "stderr_sha256": "s2"})
        self.assertEqual(EnvCommandResult("x", None, False, True, 1.0, "", "", "", "").to_dict()["command"], "x")

    def test_validate_runtime_config_fails_closed(self):
        from unittest import mock

        from factonio.foundation.ports import EnvRunnerConfig
        from factonio.foundation.registries import Registry, validate_runtime_config

        self.assertEqual(validate_runtime_config({"runner": "host"}), EnvRunnerConfig("host"))
        with self.assertRaisesRegex(ValueError, "^runtime must be a mapping with a 'runner' key$"):
            validate_runtime_config(["host"])
        for raw in ({"runner": "nix"}, {"runner": 1}, {}):
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, "^runtime.runner must be one of host, "
                                                                             "mise, devcontainer$"):
                validate_runtime_config(raw)
        liar: Registry[Any] = Registry("env_runner")
        liar.register("liar", mock.Mock(validate_config=mock.Mock(return_value=EnvRunnerConfig("host"))))
        for registry, error in ((liar, ValueError), (Registry("env_runner"), RuntimeError)):
            with mock.patch("factonio.foundation.registries.ENV_RUNNER_REGISTRY", registry), self.assertRaises(error):
                validate_runtime_config({"runner": "liar"})


if __name__ == "__main__":
    unittest.main()
