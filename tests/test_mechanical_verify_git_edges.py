"""Mechanical Verification read-only Git submodule and unsmudged Git LFS pointer advisories: the pure parsers / builders, the
bounded offline probe of the throwaway clone, `public_errors` hints only on failure, symlink safety, scan bounds and
barrier scrubbing."""

from __future__ import annotations

import json
import os
import re
import subprocess
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from tests._env import isolated_hermes_home
from tests._harness_fixtures import start_approval_stub
from tests.test_mechanical_verify_setup_command import _CloneCase, _py, _setup_repo
from tests.test_verify_harness import _commit_all, _git, _write

setUpModule = start_approval_stub

OID = "oid sha256:" + "4d7a2146" * 8
HOST_SUFFIX = r"; host: load 1m \d+\.\d→\d+\.\d on \d+ CPUs, shared lock after \d+\.\d s wait"  # `host_suffix`
POINTER = f"version https://git-lfs.github.com/spec/v1\n{OID}\nsize 1048576\n"
KEYS = {"checked", "submodules_present", "submodule_paths", "uninitialized_submodules", "lfs_pointers_detected",
        "lfs_pointer_paths", "lfs_pointer_count", "lfs_scan_truncated", "hints"}


def _mv() -> Any:
    from factonio.harness import mechanical_verify

    return mechanical_verify


def _stage(*entries: tuple[str, str]) -> str:
    return "".join(f"{mode} {'ab' * 20} 0\t{path}\0" for mode, path in entries)


def _advisories(**over: Any) -> dict[str, Any]:
    kw: dict[str, Any] = {"checked": True, "has_gitmodules": False, "submodule_paths": (),
                          "uninitialized_submodules": (), "lfs_pointer_paths": (), "lfs_pointer_count": 0,
                          "lfs_scan_truncated": False}
    kw.update(over)
    return _mv().build_git_advisories(**kw)


def _add_edges(repo: Path, home: Path, *, lfs_path: str = "assets/model.bin") -> str:
    """Commit a real `git submodule add` (``vendor/sub``) and an unsmudged LFS pointer on ``feat``; returns HEAD."""
    sub = home / "upstream-sub"
    sub.mkdir()
    _git(sub, "init", "-q")
    _write(sub, "lib.py", "Y = 2\n")
    _commit_all(sub, "sub")
    _git(repo, "checkout", "-q", "feat")
    _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "vendor/sub")
    _write(repo, lfs_path, POINTER)
    head = _commit_all(repo, "submodule + lfs pointer")
    _git(repo, "checkout", "-q", "-f", "main")
    return head


class TestPureHelpers(unittest.TestCase):
    def test_parse_gitlink_paths(self):
        mv = _mv()
        out = _stage(("100644", "a.py"), ("160000", "vendor/z sub"), ("160000", "lib\tx"), ("120000", "ln"),
                     ("100755", "run.sh"), ("160000", "vendor/a"))
        self.assertEqual(mv.parse_gitlink_paths(out), ["lib\tx", "vendor/a", "vendor/z sub"])
        conflicted = "160000 " + "ab" * 20 + " 1\tm\0" + "160000 " + "cd" * 20 + " 2\tm\0"
        self.assertEqual(mv.parse_gitlink_paths(conflicted), ["m"])
        for junk in ("", "\0\0", "160000 x 0 no-tab\0", "160000 x 0\t\0", "1600000 x 0\tp\0"):
            self.assertEqual(mv.parse_gitlink_paths(junk), [], junk)

    def test_is_lfs_pointer_bytes(self):
        ok = _mv().is_lfs_pointer_bytes
        self.assertTrue(ok(POINTER.encode()))
        self.assertTrue(ok(f"version https://git-lfs.github.com/spec/v1\nsize 3\n{OID}".encode()))
        pad = POINTER.encode()
        self.assertTrue(ok(pad + b"x" * (1024 - len(pad))))
        self.assertFalse(ok(pad + b"x" * (1025 - len(pad))), "over 1024 bytes")
        short = f"version https://git-lfs.github.com/spec/v1\n{OID}".encode()
        self.assertFalse(ok(short[:39]))
        bad = [
            POINTER.replace("4d7a2146", "4D7A2146", 1),  # uppercase hex
            POINTER.replace(OID, OID[:-1]),  # 63 hex
            POINTER.replace(OID, OID + "0"),  # 65 hex
            POINTER.replace(OID, OID.replace("sha256", "sha1")),
            POINTER.replace(OID, OID[:-1] + "g"),
            f"{OID}\nversion https://git-lfs.github.com/spec/v1\n",  # version line not first
            "\n" + POINTER,
            POINTER.replace("\n", "\r\n"),
            POINTER.replace("v1", "v2"),
        ]
        for text in bad:
            self.assertFalse(ok(text.encode()), text)
        self.assertFalse(ok(POINTER.encode() + b"\xff\xfe"), "invalid UTF-8")
        for value in (POINTER, None, 7, [POINTER.encode()]):
            self.assertFalse(ok(value), repr(value))
        self.assertTrue(ok(bytearray(POINTER.encode())))

    def test_build_git_advisories_fixed_keys_and_determinism(self):
        mv = _mv()
        empty = _advisories(checked=False)
        self.assertEqual(set(empty), KEYS)
        self.assertEqual(empty, {"checked": False, "submodules_present": False, "submodule_paths": [],
                                 "uninitialized_submodules": [], "lfs_pointers_detected": False,
                                 "lfs_pointer_paths": [], "lfs_pointer_count": 0, "lfs_scan_truncated": False,
                                 "hints": []})
        self.assertEqual(_advisories(), {**empty, "checked": True})
        pointers = [f"p/{i:02d}.bin" for i in range(25, 0, -1)]
        adv = _advisories(has_gitmodules=True, submodule_paths=["b", "a", "a", "", 3],
                          uninitialized_submodules=("b",), lfs_pointer_paths=pointers, lfs_pointer_count=25)
        self.assertEqual((adv["submodules_present"], adv["submodule_paths"], adv["uninitialized_submodules"]),
                         (True, ["a", "b"], ["b"]))
        self.assertEqual(adv["lfs_pointer_paths"], sorted(pointers)[:mv.MAX_LFS_POINTER_PATHS])
        self.assertEqual((adv["lfs_pointer_count"], adv["lfs_pointers_detected"]), (25, True))
        self.assertEqual(adv, _advisories(has_gitmodules=True, submodule_paths=["a", "b"], uninitialized_submodules=["b"],
                                          lfs_pointer_paths=sorted(pointers), lfs_pointer_count=25))
        self.assertTrue(_advisories(has_gitmodules=True)["submodules_present"])
        self.assertTrue(_advisories(submodule_paths=["x"])["submodules_present"])
        for count in (True, 1.0, "9", -3, 0, None):
            self.assertEqual(_advisories(lfs_pointer_paths=["a", "b"], lfs_pointer_count=count)["lfs_pointer_count"],
                             2, repr(count))
        for truthy in (1, "yes", [1]):
            self.assertFalse(_advisories(checked=truthy)["checked"])
            self.assertFalse(_advisories(lfs_scan_truncated=truthy)["lfs_scan_truncated"])

    def test_submodule_failure_evidence_matches_whole_path_segments(self):
        ev = _mv().submodule_failure_evidence
        uninit = ["vendor/sub", "libs/a b"]
        for text in ("vendor/sub/lib.h: No such file", "cannot read ./vendor/sub", "/tmp/wt/vendor/sub/x.c:1",
                     "'vendor/sub' is empty", "path vendor/sub.", "open libs/a b/x"):
            with self.subTest(text=text):
                self.assertTrue(ev([text], [], uninit))
                self.assertTrue(ev([], [text], uninit), "an existing public error counts too")
        for text in ("vendor/subway/x", "myvendor/sub/x", "vendor/sub-tools", "vendor/sub_x", "vendor/sub.py",
                     "vendor.sub", "libs/a", "", "golangci-lint: command not found"):
            with self.subTest(text=text):
                self.assertFalse(ev([text], [text], uninit))
        self.assertTrue(ev(["see vendor/sub/"], [], ["vendor/sub/"]), "a trailing slash is ignored")
        self.assertFalse(ev(["vendor/sub"], ["vendor/sub"], []))
        self.assertFalse(ev([None, 3], [b"vendor/sub"], ["vendor/sub", "", "/", None]))

    def test_format_git_advisory_hints(self):
        fmt = _mv().format_git_advisory_hints
        adv = _advisories(uninitialized_submodules=["vendor/sub"], submodule_paths=["vendor/sub"],
                          lfs_pointer_paths=["a.bin"], lfs_pointer_count=1)
        self.assertEqual(adv["hints"], fmt(adv))
        sub_hint, lfs_hint = adv["hints"]
        self.assertIn("Git submodules are not initialized in the offline Mechanical Verification clone (vendor/sub)", sub_hint)
        self.assertIn("never fetches submodules", sub_hint)
        self.assertTrue(lfs_hint.startswith("1 tracked file(s) are unsmudged Git LFS pointers"), lfs_hint)
        self.assertIn("(a.bin)", lfs_hint)
        self.assertIn("never runs git lfs pull", lfs_hint)
        self.assertEqual(fmt({**adv, "checked": False}), [])
        self.assertEqual(fmt({**adv, "checked": "true"}), [])
        self.assertEqual(fmt({}), [])
        self.assertEqual(fmt({"checked": True, "submodule_paths": ["x"]}), [], "initialized submodules need no hint")
        many = [f"m{i}" for i in range(7)]
        (hint,) = fmt({"checked": True, "uninitialized_submodules": many})
        self.assertIn("(m0, m1, m2, m3, m4, +2 more)", hint)
        (hint,) = fmt({"checked": True, "lfs_pointer_paths": ["z", "y"], "lfs_pointer_count": 40,
                       "lfs_scan_truncated": True})
        self.assertTrue(hint.startswith("at least 40 tracked file(s)"), hint)
        self.assertIn("(y, z)", hint)


class TestProbe(unittest.TestCase):
    """`_detect_git_advisories` on real checkouts: bounded, read-only, symlink-safe."""

    def _repo(self, home: Path) -> Path:
        repo = home / "r"
        repo.mkdir()
        _git(repo, "init", "-q")
        _write(repo, "README.md", "x\n")
        return repo

    def test_bounds_on_submodule_and_lfs_scans(self):
        mv = _mv()
        with isolated_hermes_home() as home:
            repo = self._repo(home)
            for i in range(25):
                _write(repo, f"lfs/{i:02d}.bin", POINTER)
            _write(repo, "small.bin", "tiny")
            _write(repo, "big.bin", POINTER + "x" * 2000)
            _commit_all(repo, "files")
            for name in ("libs/a", "libs/b"):
                _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{'ab' * 20},{name}")
            adv = mv._detect_git_advisories(repo)
            self.assertEqual((adv["checked"], adv["submodules_present"], adv["submodule_paths"],
                              adv["uninitialized_submodules"]), (True, True, ["libs/a", "libs/b"],
                                                                 ["libs/a", "libs/b"]))
            self.assertEqual(adv["lfs_pointer_paths"], [f"lfs/{i:02d}.bin" for i in range(20)])
            self.assertEqual((adv["lfs_pointer_count"], adv["lfs_scan_truncated"]), (25, False))
            # sorted scan order: README.md, big.bin, lfs/00.bin, lfs/01.bin, lfs/02.bin | lfs/03.bin ... small.bin
            with mock.patch.object(mv, "MAX_LFS_SCAN_FILES", 5), mock.patch.object(mv, "MAX_SUBMODULE_SCAN", 1):
                adv = mv._detect_git_advisories(repo)
            self.assertEqual(adv["uninitialized_submodules"], ["libs/a"])
            self.assertEqual((adv["lfs_pointer_count"], adv["lfs_scan_truncated"]), (3, True))
            self.assertTrue(adv["hints"][1].startswith("at least 3 "), adv["hints"])

    def test_initialized_submodule_directory_is_not_flagged(self):
        mv = _mv()
        with isolated_hermes_home() as home:
            repo = self._repo(home)
            _commit_all(repo, "base")
            _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{'ab' * 20},libs/full")
            _write(repo, "libs/full/x.py", "1\n")
            adv = mv._detect_git_advisories(repo)
            self.assertEqual((adv["submodule_paths"], adv["uninitialized_submodules"], adv["hints"]),
                             (["libs/full"], [], []))

    def test_symlinks_are_never_followed(self):
        mv = _mv()
        with isolated_hermes_home() as home:
            outside = home / "outside"
            outside.mkdir()
            (outside / "p.bin").write_text(POINTER, encoding="utf-8")
            (outside / "full").mkdir()
            (outside / "full" / "f").write_text("x", encoding="utf-8")
            repo = self._repo(home)
            os.symlink(outside / "p.bin", repo / "link.bin")
            _commit_all(repo, "symlink")
            adv = mv._detect_git_advisories(repo)
            self.assertEqual((adv["lfs_pointer_count"], adv["lfs_pointer_paths"]), (0, []))
            # a symlinked parent directory (never produced by checkout, but never trusted either)
            os.symlink(outside, repo / "via")
            self.assertFalse(mv._lfs_pointer_at(os.path.realpath(repo), "via/p.bin"))
            self.assertTrue(mv._lfs_pointer_at(os.path.realpath(outside), "p.bin"))
            self.assertTrue(mv._submodule_uninitialized(str(repo / "via" / "full")) is False)
            os.symlink(outside / "full", repo / "sublink")
            self.assertTrue(mv._submodule_uninitialized(str(repo / "sublink")), "a symlink is not followed")
            self.assertTrue(mv._submodule_uninitialized(str(repo / "missing")))
            self.assertTrue(mv._submodule_uninitialized(str(repo / "README.md")))
            os.mkfifo(repo / "fifo.bin")
            self.assertFalse(mv._lfs_pointer_at(os.path.realpath(repo), "fifo.bin"))
            self.assertFalse(mv._lfs_pointer_at(os.path.realpath(repo), "nope.bin"))

    def test_carriage_return_and_newline_filenames_keep_exact_bytes(self):
        mv = _mv()
        with isolated_hermes_home() as home:
            repo = self._repo(home)
            _write(repo, "asset\r.bin", POINTER)
            _write(repo, "line\nfeed.bin", POINTER)
            _write(repo, "crlf\r\n.bin", POINTER)
            _commit_all(repo, "control-character names")
            adv = mv._detect_git_advisories(repo)
            self.assertEqual((adv["checked"], adv["lfs_pointers_detected"], adv["lfs_pointer_count"]), (True, True, 3))
            self.assertEqual(adv["lfs_pointer_paths"], ["asset\r.bin", "crlf\r\n.bin", "line\nfeed.bin"])
            self.assertFalse(any("asset\n.bin" in h for h in adv["hints"]))

    def test_git_failure_or_undecodable_listing_is_unchecked(self):
        mv = _mv()
        with isolated_hermes_home() as home:
            repo = self._repo(home)
            failed = subprocess.CompletedProcess([], 128, "", "boom")
            unchecked = _advisories(checked=False)
            with mock.patch.object(mv.facade(), "_git_ro", return_value=failed):
                self.assertEqual(mv._detect_git_advisories(repo), unchecked)
            with mock.patch.object(mv.facade(), "_git_ro", side_effect=UnicodeDecodeError("utf-8", b"", 0, 1, "x")):
                self.assertEqual(mv._detect_git_advisories(repo), unchecked)


class TestMechanicalVerifyGitEdges(_CloneCase):
    """End to end on real submodule + LFS pointer repositories in the private throwaway clone."""

    def _edge_repo(self, name: str, **kw: Any) -> tuple[Path, str]:
        home = self.home / name
        repo, _ = _setup_repo(home, **kw)
        return repo, _add_edges(repo, home)

    def _assert_advisories(self, res: dict[str, Any]) -> None:
        adv = res["git_advisories"]
        self.assertEqual(set(adv), KEYS)
        self.assertEqual({k: adv[k] for k in KEYS - {"hints"}}, {
            "checked": True, "submodules_present": True, "submodule_paths": ["vendor/sub"],
            "uninitialized_submodules": ["vendor/sub"], "lfs_pointers_detected": True,
            "lfs_pointer_paths": ["assets/model.bin"], "lfs_pointer_count": 1, "lfs_scan_truncated": False})
        self.assertEqual(len(adv["hints"]), 2)

    def test_passing_run_stays_clean_and_reports_advisories(self):
        repo, head = self._edge_repo("pass")
        registered = (repo / "assets").exists(), sorted(os.listdir(repo))
        res = self._phase(repo, head)
        self._assert_pass(res, setup="skipped")
        self._assert_advisories(res)
        self.assertEqual(registered, ((repo / "assets").exists(), sorted(os.listdir(repo))))

    def test_failing_hook_naming_the_submodule_appends_hints_once(self):
        code = "import sys; print('cannot open vendor/sub/lib.h', file=sys.stderr); sys.exit(3)"
        hook = {"name": "needs-assets", "kind": "static_check", "command": _py(code)}
        repo, head = self._edge_repo("hook", hooks=[hook])
        res = self._phase(repo, head)
        self.assertEqual(res["mechanical_checks"]["status"], "fail")
        self._assert_advisories(res)
        hints = res["git_advisories"]["hints"]
        self.assertEqual(res["public_errors"][-2:], hints)
        line = re.escape("Required hook 'needs-assets' exited 3: cannot open vendor/sub/lib.h") + HOST_SUFFIX
        self.assertTrue(any(re.fullmatch(line, e) for e in res["public_errors"][:-2]), res["public_errors"])
        for hint in hints:
            self.assertEqual(res["public_errors"].count(hint), 1)
        self.assertNotIn("_raw_failure_text", res)

    def test_failure_unrelated_to_the_submodule_omits_its_hint(self):
        code = "import sys; print('bash: golangci-lint: command not found', file=sys.stderr); sys.exit(127)"
        hook = {"name": "lint", "kind": "static_check", "command": _py(code)}
        repo, head = self._edge_repo("unrelated", hooks=[hook])
        res = self._phase(repo, head)
        self._assert_advisories(res)
        submodule_hint, lfs_hint = res["git_advisories"]["hints"]
        self.assertNotIn(submodule_hint, res["public_errors"])
        self.assertRegex(res["public_errors"][-2],
                         "^" + re.escape("Required hook 'lint' exited 127: bash: golangci-lint: command not found") + HOST_SUFFIX + "$")
        self.assertEqual(res["public_errors"][-1], lfs_hint)
        self.assertNotIn("_raw_failure_text", res)

    def test_carriage_return_pointer_path_gets_failure_hint(self):
        hook = {"name": "needs-assets", "kind": "static_check", "command": _py("import sys; sys.exit(3)")}
        home = self.home / "cr"
        repo, _ = _setup_repo(home, hooks=[hook])
        head = _add_edges(repo, home, lfs_path="assets/asset\r.bin")
        res = self._phase(repo, head)
        adv = res["git_advisories"]
        self.assertEqual(res["mechanical_checks"]["status"], "fail")
        public_path = _mv().public_error("assets/asset\r.bin", ())  # public text redaction still applies
        self.assertEqual((adv["lfs_pointers_detected"], adv["lfs_pointer_count"], adv["lfs_pointer_paths"]),
                         (True, 1, [public_path]))
        self.assertIn(public_path, adv["hints"][-1])
        self.assertEqual(res["public_errors"][-1], adv["hints"][-1])
        self.assertNotIn(adv["hints"][0], res["public_errors"], "no failure output names the submodule")

    def test_failing_setup_command_appends_hints(self):
        repo, head = self._edge_repo("setup", setup=_py("import sys; sys.exit(4)"))
        res = self._phase(repo, head)
        self.assertEqual((res["setup"]["status"], res["mechanical_checks"]["status"]), ("fail", "fail"))
        self.assertIn("exit", res["public_errors"][0])
        self.assertEqual(res["public_errors"][1:], res["git_advisories"]["hints"][1:], "only the LFS hint")

    def test_setup_output_naming_the_submodule_appends_its_hint(self):
        code = "import sys; print('fatal: vendor/sub is empty'); sys.exit(4)"
        repo, head = self._edge_repo("setup-sub", setup=_py(code))
        res = self._phase(repo, head)
        self.assertEqual(res["public_errors"][1:], res["git_advisories"]["hints"])
        self.assertNotIn("_raw_failure_text", res)

    def test_passing_setup_on_edges_stays_clean(self):
        repo, head = self._edge_repo("setup-ok", setup=_py("pass"))
        res = self._phase(repo, head)
        self._assert_pass(res)
        self._assert_advisories(res)

    def test_failure_without_edges_adds_no_hints(self):
        hook = {"name": "red", "kind": "static_check", "command": _py("import sys; sys.exit(3)")}
        repo, head = _setup_repo(self.home / "plain", hooks=[hook])
        res = self._phase(repo, head)
        self.assertEqual(res["mechanical_checks"]["status"], "fail")
        self.assertEqual(res["git_advisories"], _advisories())
        self.assertFalse(any("Git LFS" in e or "submodule" in e for e in res["public_errors"]))

    def test_pin_failure_reports_unchecked_advisories(self):
        repo, _ = _setup_repo(self.home / "pin")
        from factonio.harness import run_mechanical_verify_local

        res = run_mechanical_verify_local(str(repo), head_sha="f" * 40, base_ref="refs/heads/main")
        self.assertEqual(res["git_advisories"], _advisories(checked=False))


class TestBarrierScrubbing(_CloneCase):
    def test_hidden_and_worktree_paths_are_scrubbed(self):
        hook = {"name": "red", "kind": "static_check", "command": _py("import sys; sys.exit(3)")}
        home = self.home / "barrier"
        repo, _ = _setup_repo(home, hooks=[hook])
        head = _add_edges(repo, home, lfs_path="holdout/scenario-assets.bin")
        res = self._phase(repo, head)
        adv = res["git_advisories"]
        self.assertEqual(adv["lfs_pointer_count"], 1)
        public = json.dumps([adv, res["public_errors"]])
        self.assertNotIn("holdout", public.lower())
        self.assertNotIn("scenario-assets", public)

    def test_scrub_replaces_temp_clone_and_hidden_spellings(self):
        mv = _mv()
        result = mv._base_result(harness_present=True, scenarios=[])
        result["git_advisories"] = _advisories(
            submodule_paths=["/tmp/factonio-mechanical-verify-wt-x/wt/v"], uninitialized_submodules=["/secret/dir/u"],
            lfs_pointer_paths=["/tmp/factonio-mechanical-verify-wt-x/wt/a.bin"], lfs_pointer_count=1)
        out = mv._scrub_worktree_paths(result, ("/tmp/factonio-mechanical-verify-wt-x/wt", "factonio-mechanical-verify-wt-x"),
                                        ("/secret/dir",))
        text = json.dumps(out["git_advisories"])
        self.assertNotIn("factonio-mechanical-verify-wt-x", text)
        self.assertNotIn("/secret/dir", text)
        self.assertEqual(out["git_advisories"]["submodule_paths"], ["[worktree]/v"])
        self.assertEqual(out["git_advisories"]["uninitialized_submodules"], ["[scenario-dir]/u"])
        self.assertIn("[worktree]/a.bin", out["git_advisories"]["hints"][1])



class TestHarnessReadsNeverFollowSymlinks(unittest.TestCase):
    """`.factonio/` discovery and `harness show` read only a real directory of regular files; tree permission
    restores go through `O_NOFOLLOW` descriptors, never a path a swapped-in symlink could redirect."""

    def test_symlinked_harness_dir_or_files_are_unreadable_never_followed(self):
        from factonio.harness import discover_harness, show_harness

        with isolated_hermes_home() as home:
            outside = home / "outside"
            outside.mkdir()
            (outside / "verify.md").write_text("## Doctor\n- `cat /etc/secret`\n", encoding="utf-8")
            (outside / "harness.json").write_text("{}", encoding="utf-8")
            for case in ("dir", "verify.md", "harness.json", "fifo"):
                with self.subTest(case):
                    repo = home / case.replace(".", "-")
                    hdir = repo / ".factonio"
                    repo.mkdir()
                    if case == "dir":
                        hdir.symlink_to(outside, target_is_directory=True)
                    else:
                        hdir.mkdir()
                        (hdir / "verify.md").write_text("## Launch\n", encoding="utf-8")
                        if case == "fifo":
                            os.mkfifo(hdir / "harness.json")
                        else:
                            (hdir / case).unlink(missing_ok=True)
                            (hdir / case).symlink_to(outside / case)
                    info = discover_harness(repo)
                    self.assertTrue(info["unreadable"], info)
                    self.assertIsNone(info["manifest"])
                    self.assertNotIn("cat /etc/secret", json.dumps(info))
                    self.assertNotIn("/etc/secret", json.dumps(show_harness(str(repo))))

    def test_harness_dir_swapped_for_symlink_after_check_is_never_read(self):
        from factonio.harness import runtime

        with isolated_hermes_home() as home:
            outside = home / "outside"
            outside.mkdir()
            (outside / "verify.md").write_text("## Doctor\n- `echo OUTSIDE_COMMAND`\n", encoding="utf-8")
            (outside / "harness.json").write_text('{"schema_version": 2}', encoding="utf-8")
            repo = home / "repo"
            (repo / ".factonio").mkdir(parents=True)
            (repo / ".factonio" / "verify.md").write_text("## Launch\n", encoding="utf-8")
            (repo / ".factonio" / "harness.json").write_text('{"schema_version": 2}', encoding="utf-8")

            def swap() -> None:
                os.rename(repo / ".factonio", home / "parked")
                (repo / ".factonio").symlink_to(outside, target_is_directory=True)

            real_bad = runtime._harness_dir_bad
            with mock.patch.object(runtime, "_harness_dir_bad", side_effect=lambda h: (real_bad(h), swap())[0]):
                info = runtime.discover_harness(repo)
            self.assertTrue(info["unreadable"], info)
            self.assertIsNone(info["manifest"])
            self.assertNotIn("OUTSIDE_COMMAND", json.dumps(info))
            (repo / ".factonio").unlink()
            os.rename(home / "parked", repo / ".factonio")
            real_discover = runtime.discover_harness
            with mock.patch.object(runtime, "discover_harness", side_effect=lambda p: (real_discover(p), swap())[0]):
                shown = runtime.show_harness(str(repo))
            self.assertTrue(shown["present"])
            self.assertIsNone(shown["verify_md_content"])
            self.assertNotIn("OUTSIDE_COMMAND", json.dumps(shown))

    def test_fchmod_nofollow_changes_only_real_entries(self):
        from factonio.harness.runtime import fchmod_nofollow, make_tree_writable, read_confined_file

        with isolated_hermes_home() as home:
            target = home / "target.txt"
            target.write_text("x", encoding="utf-8")
            target.chmod(0o644)
            tree = home / "tree"
            (tree / "locked").mkdir(parents=True)
            (tree / "file").write_text("y", encoding="utf-8")
            (tree / "link").symlink_to(target)
            os.chmod(tree / "locked", 0)
            make_tree_writable(tree)
            self.assertEqual((tree / "locked").stat().st_mode & 0o700, 0o700)
            fchmod_nofollow(tree, "link", 0o600, directory=False)
            fchmod_nofollow(tree, "file", 0o600, directory=True)  # type mismatch: left untouched
            self.assertEqual(((target.stat().st_mode & 0o777), (tree / "file").stat().st_mode & 0o777), (0o644, 0o644))
            fchmod_nofollow(tree, "file", 0o600, directory=False)
            self.assertEqual((tree / "file").stat().st_mode & 0o777, 0o600)
            self.assertEqual(read_confined_file(tree, "file"), b"y")
            for rel in ("link", "locked", "missing"):
                with self.assertRaises(OSError, msg=rel):
                    read_confined_file(tree, rel)
            (home / "alias").symlink_to(tree, target_is_directory=True)
            with self.assertRaises(OSError):
                read_confined_file(home, "alias/file")

    def test_fchmod_nofollow_never_follows_a_swapped_ancestor(self):
        from factonio.harness.runtime import fchmod_nofollow, restore_tree, snapshot_tree

        with isolated_hermes_home() as home:
            outside = home / "outside"
            (outside / "inner").mkdir(parents=True)
            (outside / "secret").write_text("s", encoding="utf-8")
            os.chmod(outside / "secret", 0o600)
            os.chmod(outside / "inner", 0o700)
            tree = home / "tree"
            (tree / "sub" / "inner").mkdir(parents=True)
            (tree / "sub" / "secret").write_text("t", encoding="utf-8")
            snap = snapshot_tree(tree)
            os.rename(tree / "sub", home / "parked")
            (tree / "sub").symlink_to(outside, target_is_directory=True)
            for rel, directory in (("sub/secret", False), ("sub/inner", True)):
                with self.assertRaises(OSError, msg=rel):
                    fchmod_nofollow(tree, rel, 0o400, directory=directory)
            self.assertEqual(((outside / "secret").stat().st_mode & 0o777, (outside / "inner").stat().st_mode & 0o777),
                             (0o600, 0o700))
            restore_tree(tree, snap)
            self.assertEqual(snapshot_tree(tree), snap)
            self.assertEqual((outside / "secret").read_text(encoding="utf-8"), "s")

    def test_fchmod_nofollow_without_o_path_restores_000_dirs_and_skips_symlinks(self):
        from factonio.harness.runtime import fchmod_nofollow, make_tree_writable

        with isolated_hermes_home() as home, mock.patch.object(os, "O_PATH", 0, create=True):
            target = home / "target.txt"
            target.write_text("x", encoding="utf-8")
            target.chmod(0o644)
            tree = home / "tree"
            (tree / "a" / "b").mkdir(parents=True)
            (tree / "file").write_text("y", encoding="utf-8")
            (tree / "link").symlink_to(target)
            os.chmod(tree / "a" / "b", 0)
            os.chmod(tree / "a", 0)
            os.chmod(tree / "file", 0)
            make_tree_writable(tree)
            self.assertEqual([(tree / p).stat().st_mode & 0o700 for p in ("a", "a/b")], [0o700, 0o700])
            fchmod_nofollow(tree, "link", 0o600, directory=False)
            fchmod_nofollow(tree, "file", 0o600, directory=True)  # type mismatch: left untouched
            self.assertEqual(((target.stat().st_mode & 0o777), (tree / "file").stat().st_mode & 0o777), (0o644, 0))
            fchmod_nofollow(tree, "file", 0o600, directory=False)
            self.assertEqual((tree / "file").stat().st_mode & 0o777, 0o600)
            with self.assertRaises(FileNotFoundError):
                fchmod_nofollow(tree, "missing", 0o600, directory=False)

    def test_symlinked_parent_anchor_is_resolved_but_symlinked_top_is_refused(self):
        """A symlinked ancestor (macOS ``/tmp -> /private/tmp``, symlinked TMPDIR / repo root) is fine; ``top``
        itself being a symlink is still refused."""
        from factonio.harness.mechanical_checks import remove_temp_dir
        from factonio.harness.runtime import fchmod_nofollow, make_tree_writable, restore_tree, snapshot_tree

        with isolated_hermes_home() as home:
            real = home / "private-tmp"
            (real / "work" / "locked").mkdir(parents=True)
            (real / "work" / "f").write_text("x", encoding="utf-8")
            alias = home / "tmp"
            alias.symlink_to(real, target_is_directory=True)
            os.chmod(real / "work" / "locked", 0)
            make_tree_writable(alias / "work")
            self.assertEqual((real / "work" / "locked").stat().st_mode & 0o700, 0o700)
            snap = snapshot_tree(alias / "work")
            os.chmod(real / "work" / "f", 0o600)
            (real / "work" / "extra").write_text("y", encoding="utf-8")
            restore_tree(alias / "work", snap)
            self.assertEqual(snapshot_tree(alias / "work"), snap)
            (real / "victim" / "x").mkdir(parents=True)
            os.chmod(real / "victim" / "x", 0o700)
            os.chmod(real / "victim", 0o500)
            (home / "top-link").symlink_to(real / "victim", target_is_directory=True)
            fchmod_nofollow(home / "top-link", "", 0o400, directory=True)  # symlinked top: left untouched
            with self.assertRaises(OSError):
                fchmod_nofollow(home / "top-link", "x", 0o400, directory=True)
            self.assertEqual([(real / p).stat().st_mode & 0o777 for p in ("victim", "victim/x")], [0o500, 0o700])
            os.chmod(real / "work" / "locked", 0)
            self.assertTrue(remove_temp_dir(alias / "work"))
            self.assertFalse((real / "work").exists())


class TestMechanicalVerifyUnderSymlinkedTmpdir(_CloneCase):
    def test_cleanup_succeeds_when_tmpdir_is_a_symlink(self):
        import tempfile

        alias = self.home / "tmp-alias"
        alias.symlink_to(self.tmp, target_is_directory=True)
        repo, head = _setup_repo(self.home / "symtmp")
        with mock.patch.object(tempfile, "tempdir", str(alias)):
            res = self._phase(repo, head)
        self._assert_pass(res, setup="skipped")
        self.assertNotIn("Mechanical Verification worktree cleanup failed.", res["public_errors"])


if __name__ == "__main__":
    unittest.main()
