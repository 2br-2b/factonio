"""`linguist-generated` trunk-drift classification (Unit 1): the pure `parse_check_attr_z` parser, the
`classify_generated_paths` shell reading `.gitattributes` strictly from the target base ref, the additive
`assess_trunk_drift` fields and `generated_rebase_required` policy, and the `conflicts_only` non-waiver."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any, Optional
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._repo_fixtures import _git, _git_env

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

ATTR = b"linguist-generated"


def _triplets(*rows: tuple[bytes, bytes]) -> bytes:
    return b"".join(path + b"\0" + ATTR + b"\0" + value + b"\0" for path, value in rows)


def _write(root: Path, files: dict[Any, str]) -> None:
    for name, content in files.items():
        raw = name if isinstance(name, bytes) else name.encode("utf-8")
        path = Path(os.fsdecode(os.path.join(os.fsencode(root), raw)))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _commit(repo: Path, files: dict[Any, str], msg: str, delete: tuple[Any, ...] = ()) -> str:
    _write(repo, files)
    for name in delete:
        _git(repo, "rm", "-q", "-f", "--", os.fsdecode(name))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


GITATTRIBUTES = "\n".join([
    "dist/** linguist-generated=true",
    "upper.js linguist-generated=TRUE",
    "bare.js linguist-generated",
    "unset.js -linguist-generated",
    "false.js linguist-generated=false",
    ".github/** linguist-generated=true",
    "",
])


class DriftRepo:
    """Bare origin + `seed` clone (main and `feat`) + operator clone that fetched both."""

    def __init__(self, home: Path, base: dict[Any, str], pr: dict[Any, str], trunk: dict[Any, str]) -> None:
        origin = home / "origin.git"
        _git(home, "init", "-q", "--bare", "-b", "main", str(origin))
        self.seed = home / "seed"
        _git(home, "clone", "-q", str(origin), str(self.seed))
        _git(self.seed, "symbolic-ref", "HEAD", "refs/heads/main")
        _commit(self.seed, {".gitattributes": GITATTRIBUTES, **base}, "init")
        _git(self.seed, "push", "-q", "origin", "main")
        _git(self.seed, "checkout", "-q", "-b", "feat")
        _commit(self.seed, pr, "feature")
        _git(self.seed, "push", "-q", "origin", "feat")
        _git(self.seed, "checkout", "-q", "main")
        if trunk:
            _commit(self.seed, trunk, "trunk")
            _git(self.seed, "push", "-q", "origin", "main")
        self.local = home / "local"
        _git(home, "clone", "-q", str(origin), str(self.local))

    def drift(self) -> dict[str, Any]:
        from factonio.repos import assess_trunk_drift

        return assess_trunk_drift(self.local, "origin/feat")


BASE = {"a.txt": "a\n", "b.txt": "b\n", "dist/bundle.js": "v1\n", ".github/workflows/ci.yml": "on: push\n"}


def _eval(drift: dict[str, Any], policy: str = "conflicts_only") -> dict[str, Any]:
    from factonio.repos.pr_gate import evaluate_overlap_rebase_drift

    out = evaluate_overlap_rebase_drift(drift, overlap_rebase_policy=policy, mergeable_u="MERGEABLE",
                                        merge_state_u="CLEAN")
    assert out is not None
    return out


class TestParseCheckAttrZ(unittest.TestCase):
    def test_values_classify_generated_and_non_generated(self):
        from factonio.repos.git_ops import parse_check_attr_z

        rows = [(b"t", b"true"), (b"T", b"TRUE"), (b"m", b"True"), (b"s", b"set"), (b"u", b"unset"),
                (b"f", b"false"), (b"x", b"unspecified"), (b"o", b"other"), (b"S", b"SET")]
        self.assertEqual(parse_check_attr_z(_triplets(*rows)), {b"t", b"T", b"m", b"s"})
        self.assertEqual(parse_check_attr_z(b""), set())
        self.assertEqual(parse_check_attr_z(_triplets((b"we\xffird \n\"x\"", b"true"))), {b"we\xffird \n\"x\""})

    def test_malformed_output_fails_closed(self):
        from factonio.repos.git_ops import parse_check_attr_z

        good = _triplets((b"a", b"true"), (b"b", b"unset"))
        for bad in (
            good[:-1],  # missing final NUL
            good[:-6],  # truncated mid-value
            b"a\0linguist-generated\0",  # two fields
            b"a\0linguist-generated\0true\0b\0",  # dangling path
            _triplets((b"", b"true")),  # empty path
            b"a\0diff\0true\0",  # another attribute
            b"\0",
            "a\0linguist-generated\0true\0",  # text, not bytes
            None,
        ):
            with self.subTest(bad=bad):
                self.assertIsNone(parse_check_attr_z(bad))


@unittest.skipUnless(shutil.which("git"), "git is required")
class TestClassifyGeneratedPaths(unittest.TestCase):
    def _repo(self, home: Path) -> Path:
        repo = home / "r"
        _git(home, "init", "-q", "-b", "main", str(repo))
        _commit(repo, {".gitattributes": GITATTRIBUTES, "README.md": "r\n"}, "init")
        return repo

    def test_reads_attributes_from_the_source_ref_only(self):
        from factonio.repos.git_ops import classify_generated_paths

        with isolated_hermes_home(stores=True) as home, _git_env():
            repo = self._repo(home)
            paths = [b"dist/a.js", b"upper.js", b"bare.js", b"unset.js", b"false.js", b"README.md",
                     b"dist/we\xffird name.js", b"dist/tab\there\"q\".js"]
            expected = {b"dist/a.js", b"upper.js", b"bare.js", b"dist/we\xffird name.js", b"dist/tab\there\"q\".js"}
            self.assertEqual(classify_generated_paths(repo, "HEAD", paths), (expected, True))

            (repo / ".gitattributes").write_text("README.md linguist-generated\ndist/** -linguist-generated\n")
            self.assertEqual(classify_generated_paths(repo, "HEAD", paths), (expected, True))
            _git(repo, "checkout", "-q", "-b", "pr")
            _commit(repo, {}, "spoof attributes on the PR branch")
            self.assertEqual(classify_generated_paths(repo, "main", paths), (expected, True))
            self.assertEqual(_git(repo, "status", "--porcelain"), "")

    def test_no_paths_makes_zero_git_calls(self):
        from factonio.repos import git_ops

        with mock.patch.object(git_ops, "run_git", side_effect=AssertionError("git called")):
            self.assertEqual(git_ops.classify_generated_paths(Path("/nonexistent"), "origin/main", []), (set(), True))
            self.assertEqual(git_ops.classify_generated_paths(Path("/nonexistent"), "-x", iter(())), (set(), True))

    def test_git_failure_and_malformed_output_fail_closed(self):
        from factonio.repos import git_ops

        with isolated_hermes_home(stores=True) as home, _git_env():
            repo = self._repo(home)
            self.assertEqual(git_ops.classify_generated_paths(repo, "no/such/ref", [b"dist/a.js"]), (set(), False))
            self.assertEqual(git_ops.classify_generated_paths(home / "missing", "HEAD", [b"dist/a.js"]),
                             (set(), False))

            real = git_ops.run_git

            def fake(stdout: Any, rc: int = 0) -> Any:
                def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
                    if "check-attr" in args:
                        return subprocess.CompletedProcess(args, rc, stdout, b"")
                    return real(args, **kwargs)
                return run

            cases = [
                (_triplets((b"a", b"true")), 1),  # non-zero exit
                (_triplets((b"a", b"true"))[:-1], 0),  # truncated
                (_triplets((b"a", b"true")), 0),  # does not cover b
                (_triplets((b"a", b"true"), (b"zz", b"true")), 0),  # foreign path
                ("a\0linguist-generated\0true\0b\0linguist-generated\0true\0", 0),  # text output
            ]
            for stdout, rc in cases:
                with self.subTest(stdout=stdout, rc=rc), mock.patch.object(git_ops, "run_git", fake(stdout, rc)):
                    self.assertEqual(git_ops.classify_generated_paths(repo, "HEAD", [b"a", b"b"]), (set(), False))
            for name in ("rev-parse", "check-attr"):
                with self.subTest(fail=name), mock.patch.object(
                        git_ops, "run_git", side_effect=lambda args, n=name, **kw: subprocess.CompletedProcess(
                            args, 128, "", "boom") if n in args else real(args, **kw)):
                    self.assertEqual(git_ops.classify_generated_paths(repo, "HEAD", [b"dist/a.js"]), (set(), False))
            tree = _git(repo, "rev-parse", "HEAD^{tree}")
            self.assertEqual(git_ops.classify_generated_paths(repo, tree, [b"dist/a.js"]), (set(), False))
        for paths, ref in (([b"a\0b"], "HEAD"), ([b""], "HEAD"), (["a"], "HEAD"), ([b"a"], "-x"), ([b"a"], " ")):
            with self.subTest(paths=paths, ref=ref), mock.patch.object(git_ops, "run_git",
                                                                     side_effect=AssertionError("git called")):
                self.assertEqual(git_ops.classify_generated_paths(Path("."), ref, paths), (set(), False))

    def test_runs_check_attr_in_an_isolated_config_less_git_dir(self):
        from factonio.foundation import git_cli
        from factonio.repos import git_ops

        with isolated_hermes_home(stores=True) as home, _git_env():
            repo = self._repo(home)
            sha = _git(repo, "rev-parse", "HEAD")
            seen: dict[str, Any] = {}
            real = git_cli.subprocess.run

            def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
                if "check-attr" in argv:
                    git_dir = Path(argv[1].split("=", 1)[1])
                    seen.update(argv=argv, git_dir_entries=sorted(os.listdir(git_dir)), **kwargs)
                return real(argv, **kwargs)

            with git_cli.use_runner(runner):
                self.assertEqual(git_ops.classify_generated_paths(repo, "main", [b"README.md", b"dist/a", b"dist/a"]),
                                 ({b"dist/a"}, True))
            self.assertEqual(seen["argv"][2:], ["--no-optional-locks", "-c", "core.bare=true", "-c",
                                                f"core.attributesFile={os.devnull}", "check-attr", f"--source={sha}",
                                                "--stdin", "-z", "linguist-generated", "--"])
            self.assertEqual(seen["git_dir_entries"], ["HEAD", "refs"])
            self.assertEqual(seen["input"], b"README.md\0dist/a\0")
            self.assertNotIn("text", seen)
            env = seen["env"]
            self.assertEqual((env["GIT_CONFIG_NOSYSTEM"], env["GIT_ATTR_NOSYSTEM"], env["GIT_CONFIG_GLOBAL"]),
                             ("1", "1", os.devnull))
            self.assertEqual(Path(env["GIT_OBJECT_DIRECTORY"]), (repo / ".git" / "objects").resolve())
            self.assertNotIn("XDG_CONFIG_HOME", env)
            self.assertEqual(env["HOME"], seen["cwd"])
            self.assertFalse(Path(seen["cwd"]).exists(), "temporary GIT_DIR must be removed")
            self.assertFalse(str(repo) in seen["cwd"])

    def test_local_global_and_system_attribute_sources_are_ignored(self):
        from factonio.repos.git_ops import classify_generated_paths

        paths = [b"dist/a.js", b"README.md", b"sub/x.js", b"sub/y.js"]
        expected = ({b"dist/a.js", b"sub/y.js"}, True)
        with isolated_hermes_home(stores=True) as home, _git_env():
            repo = self._repo(home)
            _commit(repo, {"sub/.gitattributes": "*.js linguist-generated\nx.js -linguist-generated\n"}, "nested")
            self.assertEqual(classify_generated_paths(repo, "HEAD", paths), expected)
            (repo / ".git" / "info").mkdir(exist_ok=True)
            (repo / ".git" / "info" / "attributes").write_text(
                "dist/** -linguist-generated\nREADME.md linguist-generated=true\nsub/x.js linguist-generated\n")
            self.assertEqual(classify_generated_paths(repo, "HEAD", paths), expected)
            for name, body in (("strip", "dist/** -linguist-generated\nsub/** -linguist-generated\n"),
                               ("add", "README.md linguist-generated=true\nsub/x.js linguist-generated\n")):
                attrs = home / f"attrs-{name}"
                attrs.write_text(body)
                xdg = home / f"xdg-{name}"
                (xdg / "git").mkdir(parents=True)
                (xdg / "git" / "attributes").write_text(body)
                fake_home = home / f"home-{name}"
                (fake_home / ".config" / "git").mkdir(parents=True)
                (fake_home / ".config" / "git" / "attributes").write_text(body)
                gcfg = home / f"gitconfig-{name}"
                gcfg.write_text(f"[core]\n\tattributesFile = {attrs}\n")
                _git(repo, "config", "core.attributesFile", str(attrs))
                env = {"GIT_CONFIG_GLOBAL": str(gcfg), "XDG_CONFIG_HOME": str(xdg), "HOME": str(fake_home),
                       "GIT_ATTR_SOURCE": "HEAD"}
                with self.subTest(source=name), mock.patch.dict(os.environ, env):
                    self.assertEqual(classify_generated_paths(repo, "HEAD", paths), expected)
                _git(repo, "config", "--unset", "core.attributesFile")
            self.assertEqual(_git(repo, "status", "--porcelain"), "")

    def test_linked_worktree_classifies_identically(self):
        from factonio.repos.git_ops import classify_generated_paths

        paths = [b"dist/a.js", b"README.md", b"bare.js", b"unset.js"]
        with isolated_hermes_home(stores=True) as home, _git_env():
            repo = self._repo(home)
            wt = home / "wt"
            _git(repo, "worktree", "add", "-q", "-b", "other", str(wt))
            self.assertTrue((wt / ".git").is_file())
            (wt / ".gitattributes").write_text("* -linguist-generated\n")
            (repo / ".git" / "info").mkdir(exist_ok=True)
            (repo / ".git" / "info" / "attributes").write_text("* -linguist-generated\n")
            self.assertEqual(classify_generated_paths(wt, "main", paths), ({b"dist/a.js", b"bare.js"}, True))
            self.assertEqual(classify_generated_paths(wt, "main", paths), classify_generated_paths(repo, "main", paths))


@unittest.skipUnless(shutil.which("git"), "git is required")
class TestAssessTrunkDriftGenerated(unittest.TestCase):
    def _drift(self, pr: dict[Any, str], trunk: dict[Any, str], base: Optional[dict[Any, str]] = None) -> Any:
        self._home_cm = isolated_hermes_home(stores=True)
        home = self._home_cm.__enter__()
        self.addCleanup(self._home_cm.__exit__, None, None, None)
        env = _git_env()
        env.__enter__()
        self.addCleanup(env.__exit__, None, None, None)
        self.repo = DriftRepo(home, {**BASE, **(base or {})}, pr, trunk)
        return self.repo.drift()

    def test_generated_only_overlap_requires_rebase_and_is_never_waived(self):
        drift = self._drift({"dist/bundle.js": "pr\n", "a.txt": "pr\n"}, {"dist/bundle.js": "trunk\n"})
        self.assertTrue(drift["ok"], drift)
        self.assertEqual((drift["policy"], drift["rebase_required"]), ("generated_rebase_required", True))
        self.assertEqual((drift["overlapping_files"], drift["has_overlap"]), (["dist/bundle.js"], True))
        self.assertEqual(drift["generated_overlapping_files"], ["dist/bundle.js"])
        self.assertEqual(drift["non_generated_overlapping_files"], [])
        self.assertIs(drift["generated_only_overlap"], True)
        self.assertIs(drift["generated_attr_checked"], True)
        out = _eval(drift)
        self.assertEqual((out["policy"], out["rebase_required"], out["overlap_waived"]),
                         ("generated_rebase_required", True, False))

    def test_each_attribute_value(self):
        files = ("upper.js", "bare.js", "unset.js", "false.js", "plain.js")
        base = {f: "v1\n" for f in files}
        for name, generated in zip(files, (True, True, False, False, False), strict=True):
            with self.subTest(name=name):
                drift = self._drift({name: "pr\n"}, {name: "trunk\n"}, base)
                expected = "generated_rebase_required" if generated else "overlap_rebase_required"
                self.assertEqual(drift["policy"], expected)
                self.assertEqual(drift["generated_overlapping_files"], [name] if generated else [])
                self.assertEqual(drift["non_generated_overlapping_files"], [] if generated else [name])
                self.assertEqual(_eval(drift)["overlap_waived"], not generated)

    def test_mixed_overlap_stays_overlap_and_is_not_waived(self):
        drift = self._drift({"dist/bundle.js": "pr\n", "a.txt": "pr\n"},
                            {"dist/bundle.js": "trunk\n", "a.txt": "trunk\n"})
        self.assertEqual((drift["policy"], drift["rebase_required"]), ("overlap_rebase_required", True))
        self.assertEqual(drift["overlapping_files"], ["a.txt", "dist/bundle.js"])
        self.assertEqual(drift["generated_overlapping_files"], ["dist/bundle.js"])
        self.assertEqual(drift["non_generated_overlapping_files"], ["a.txt"])
        self.assertIs(drift["generated_only_overlap"], False)
        out = _eval(drift)
        self.assertEqual((out["policy"], out["rebase_required"], out["overlap_waived"]),
                         ("overlap_rebase_required", True, False))

    def test_pure_hand_authored_overlap_still_waives(self):
        drift = self._drift({"a.txt": "pr\n"}, {"a.txt": "trunk\n", "dist/bundle.js": "trunk\n"})
        self.assertEqual(drift["policy"], "overlap_rebase_required")
        self.assertEqual((drift["generated_overlapping_files"], drift["generated_attr_checked"]), ([], True))
        out = _eval(drift)
        self.assertEqual((out["policy"], out["rebase_required"], out["overlap_waived"]),
                         ("overlap_allowed", False, True))
        self.assertEqual(_eval(drift, "strict")["policy"], "overlap_rebase_required")

    def test_pr_branch_and_working_tree_cannot_spoof_or_strip_the_attribute(self):
        spoof = ".gitattributes"
        drift = self._drift({spoof: "a.txt linguist-generated\n", "a.txt": "pr\n"}, {"a.txt": "trunk\n"})
        self.assertEqual(drift["policy"], "overlap_rebase_required")
        self.assertEqual(drift["generated_overlapping_files"], [])
        (self.repo.local / ".gitattributes").write_text("a.txt linguist-generated\n")
        self.assertEqual(self.repo.drift()["generated_overlapping_files"], [])
        self.assertTrue(_eval(self.repo.drift())["overlap_waived"])

        drift = self._drift({spoof: "dist/** -linguist-generated\n", "dist/bundle.js": "pr\n"},
                            {"dist/bundle.js": "trunk\n"})
        self.assertEqual(drift["policy"], "generated_rebase_required")
        (self.repo.local / ".gitattributes").write_text("dist/** -linguist-generated\n")
        self.assertEqual(self.repo.drift()["policy"], "generated_rebase_required")

    def test_local_info_and_global_attributes_cannot_strip_or_add_the_marker(self):
        drift = self._drift({"dist/bundle.js": "pr\n", "plain.py": "pr\n"},
                            {"dist/bundle.js": "trunk\n"}, {"plain.py": "v1\n"})
        self.assertEqual(drift["policy"], "generated_rebase_required")
        info = self.repo.local / ".git" / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_text("dist/bundle.js -linguist-generated\n")
        global_attrs = self.repo.local.parent / "global-attrs"
        global_attrs.write_text("dist/** -linguist-generated\n")
        _git(self.repo.local, "config", "core.attributesFile", str(global_attrs))
        drift = self.repo.drift()
        self.assertEqual((drift["policy"], drift["rebase_required"]), ("generated_rebase_required", True))
        self.assertEqual(drift["generated_overlapping_files"], ["dist/bundle.js"])
        self.assertIs(drift["generated_attr_checked"], True)
        out = _eval(drift)
        self.assertEqual((out["policy"], out["rebase_required"], out["overlap_waived"]),
                         ("generated_rebase_required", True, False))

        drift = self._drift({"plain.py": "pr\n"}, {"plain.py": "trunk\n"}, {"plain.py": "v1\n"})
        info = self.repo.local / ".git" / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_text("plain.py linguist-generated=true\n")
        global_attrs = self.repo.local.parent / "global-attrs"
        global_attrs.write_text("plain.py linguist-generated\n")
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(global_attrs.parent / "gcfg")}):
            (global_attrs.parent / "gcfg").write_text(f"[core]\n\tattributesFile = {global_attrs}\n")
            drift = self.repo.drift()
        self.assertEqual((drift["policy"], drift["generated_overlapping_files"]), ("overlap_rebase_required", []))
        self.assertEqual(drift["non_generated_overlapping_files"], ["plain.py"])

    def test_trunk_ref_attributes_apply_to_newly_generated_paths(self):
        drift = self._drift({"a.txt": "pr\n"}, {".gitattributes": "a.txt linguist-generated\n", "a.txt": "trunk\n"})
        self.assertEqual(drift["policy"], "generated_rebase_required")

    def test_workflow_drift_takes_precedence(self):
        drift = self._drift({".github/workflows/ci.yml": "pr\n"}, {".github/workflows/ci.yml": "trunk\n"})
        self.assertEqual((drift["policy"], drift["rebase_required"]), ("workflow_rebase_required", True))
        self.assertEqual(drift["generated_overlapping_files"], [".github/workflows/ci.yml"])
        self.assertIs(drift["generated_only_overlap"], True)
        self.assertFalse(_eval(drift)["overlap_waived"])

    def test_non_utf8_and_special_character_paths(self):
        weird = b"dist/we\xffird \"q\"\tname.js"
        drift = self._drift({weird: "pr\n", "dist/sp ace.js": "pr\n"}, {weird: "trunk\n", "dist/sp ace.js": "t\n"},
                            {weird: "v1\n", "dist/sp ace.js": "v1\n"})
        self.assertEqual(drift["policy"], "generated_rebase_required")
        shown = weird.decode("utf-8", "replace")
        self.assertEqual(drift["generated_overlapping_files"], sorted([shown, "dist/sp ace.js"]))
        self.assertEqual(json.loads(json.dumps(drift))["generated_overlapping_files"],
                         drift["generated_overlapping_files"])
        self.assertNotIn("\\", "".join(drift["overlapping_files"]))

    def test_attribute_lookup_failure_fails_closed(self):
        from factonio.foundation import git_cli
        from factonio.repos import git_ops

        real = git_cli.run_git

        def broken(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
            if "check-attr" in args:
                return subprocess.CompletedProcess(args, 128, b"", b"fatal: boom")
            return real(args, **kwargs)

        def malformed(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
            if "check-attr" in args:
                return subprocess.CompletedProcess(args, 0, b"dist/bundle.js\0linguist-generated\0", b"")
            return real(args, **kwargs)

        self._drift({"dist/bundle.js": "pr\n"}, {"dist/bundle.js": "trunk\n"})
        for stub in (broken, malformed):
            with self.subTest(stub=stub.__name__), mock.patch.object(git_ops, "run_git", side_effect=stub):
                drift = self.repo.drift()
            self.assertTrue(drift["ok"], drift)
            self.assertEqual((drift["policy"], drift["rebase_required"]), ("overlap_rebase_required", True))
            self.assertIs(drift["generated_attr_checked"], False)
            self.assertIs(drift["generated_only_overlap"], False)
            self.assertEqual(drift["generated_overlapping_files"], [])
            self.assertEqual(drift["non_generated_overlapping_files"], ["dist/bundle.js"])
            out = _eval(drift)
            self.assertEqual((out["policy"], out["overlap_waived"]), ("overlap_rebase_required", False))

    def test_disjoint_drift_runs_no_attribute_lookup(self):
        from factonio.repos import git_ops

        self._drift({"a.txt": "pr\n"}, {"b.txt": "trunk\n"})
        with mock.patch.object(git_ops, "classify_generated_paths", wraps=git_ops.classify_generated_paths) as spy, \
                mock.patch.object(git_ops, "parse_check_attr_z", side_effect=AssertionError("parsed")):
            drift = self.repo.drift()
        self.assertEqual(drift["policy"], "disjoint")
        self.assertEqual(spy.call_args.args[2], set())
        self.assertEqual((drift["generated_attr_checked"], drift["generated_only_overlap"]), (True, False))


class TestPrGateSignalsGenerated(unittest.TestCase):
    def _lines(self, drift: dict[str, Any]) -> list[str]:
        from factonio.entrypoints.commands import _print_pr_gate_signals

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            _print_pr_gate_signals({"trunk_drift": drift})
        return out.getvalue().splitlines()

    def test_generated_overlap_note(self):
        base = {"policy": "generated_rebase_required", "rebase_required": True, "trunk_commits_ahead": 1,
                "has_overlap": True, "overlapping_files": ["dist/a.js"], "generated_overlapping_files": ["dist/a.js"],
                "generated_only_overlap": True, "generated_attr_checked": True}
        lines = self._lines(base)
        self.assertEqual(lines[0], "  Trunk drift: policy=generated_rebase_required rebase_required=True ahead=1")
        self.assertEqual(lines[1], "  Generated overlap (generated only; rebuild after rebase): dist/a.js")

        mixed = {**base, "policy": "overlap_rebase_required", "generated_only_overlap": False}
        self.assertIn("mixed with hand-authored files", self._lines(mixed)[1])

        failed = {**base, "policy": "overlap_rebase_required", "generated_overlapping_files": [],
                  "generated_only_overlap": False, "generated_attr_checked": False}
        self.assertIn("lookup failed", self._lines(failed)[1])

        waived = {**base, "policy": "overlap_allowed", "rebase_required": False, "overlap_waived": True,
                  "generated_overlapping_files": [], "generated_only_overlap": False}
        lines = self._lines(waived)
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].endswith(" overlap_waived=True"), lines[0])


# --- Unit 2: generated-conflict classification and guarded rebuild recovery in `restack_pr` -------------------

_BUILD_SCRIPT = """\
import json, os, pathlib, subprocess, sys
mode, log, extra = sys.argv[1], sys.argv[2], sys.argv[3:]
if "env" in extra:
    pathlib.Path(log + ".env").write_text(json.dumps(dict(os.environ)), encoding="utf-8")
with open(log, "a", encoding="utf-8") as fh:
    fh.write(pathlib.Path.cwd().name + "\\n")
a = pathlib.Path("src/a.txt").read_text(encoding="utf-8").strip()
b = pathlib.Path("src/b.txt").read_text(encoding="utf-8").strip()
body = f"{a}|{b}\\n" if mode == "single" else f"{a}\\n.\\n.\\n.\\n.\\n{b}\\n"
if mode == "multi-v2":
    body += "// rebuilt\\n"
pathlib.Path("dist").mkdir(exist_ok=True)
if "no-bundle" not in extra:
    pathlib.Path("dist/bundle.js").write_text(body, encoding="utf-8")
if "weird" in extra:
    with open(b"dist/sp ace\\xff.js", "w", encoding="utf-8") as fh:
        fh.write(f"weird {a}|{b}\\n")
if "dist-stray" in extra:
    pathlib.Path("dist/extra.js").write_text("x\\n", encoding="utf-8")
if "noisy" in extra:
    sys.stdout.buffer.write(b"build dist/weird-\\xff.js\\n")
    sys.stderr.buffer.write(b"warn \\xfe\\xff bytes\\n")
    sys.stdout.flush()
    sys.stderr.flush()
if "fail" in extra:
    sys.exit(3)
if "stray" in extra:
    pathlib.Path("stray.txt").write_text("x\\n", encoding="utf-8")
if "ignored" in extra:
    pathlib.Path("cache.junk").write_text("x\\n", encoding="utf-8")
if "touch-src" in extra:
    pathlib.Path("src/a.txt").write_text("hacked\\n", encoding="utf-8")
if "stage-src" in extra:
    pathlib.Path("src/c.txt").write_text("hacked\\n", encoding="utf-8")
    subprocess.run(["git", "add", "src/c.txt"], check=True)
if "stage-rm" in extra:
    subprocess.run(["git", "rm", "-q", "src/b.txt"], check=True)
if "stage-gen" in extra:
    subprocess.run(["git", "add", "dist/bundle.js"], check=True)
for flag in ("assume-unchanged", "skip-worktree"):
    if flag in extra:
        subprocess.run(["git", "update-index", "--" + flag, "src/b.txt"], check=True)
        pathlib.Path("src/b.txt").write_text("hacked\\n", encoding="utf-8")
if "commit" in extra:
    subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "sneaky"], check=True)
"""


def _bundle(a: str, b: str, mode: str) -> str:
    return f"{a}|{b}\n" if mode == "single" else f"{a}\n.\n.\n.\n.\n{b}\n"


class GenRestackRepo:
    """Bare origin + `seed` clone + registered operator clone; PR #7 `feat` -> `main` with built `dist/bundle.js`."""

    def __init__(self, home: Path, *, pr: list[dict[str, str]], trunk: dict[str, str], mode: str = "single",
                 pr_extra: Optional[dict[Any, str]] = None, trunk_extra: Optional[dict[Any, str]] = None,
                 base_extra: Optional[dict[Any, str]] = None, trunk_delete: tuple[Any, ...] = ()) -> None:
        self.home, self.mode = home, mode
        self.origin = home / "origin.git"
        _git(home, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.seed = home / "seed"
        _git(home, "clone", "-q", str(self.origin), str(self.seed))
        _git(self.seed, "symbolic-ref", "HEAD", "refs/heads/main")
        self.state = {"a": "A", "b": "B"}
        _commit(self.seed, {".gitattributes": "dist/** linguist-generated=true\n", **self._files({}, base_extra)}, "init")
        _git(self.seed, "push", "-q", "origin", "main")
        _git(self.seed, "checkout", "-q", "-b", "feat")
        for i, change in enumerate(pr):
            self.pr_head = _commit(self.seed, self._files(change, pr_extra if i == 0 else None), f"pr {i}")
        _git(self.seed, "push", "-q", "origin", "feat")
        _git(self.seed, "checkout", "-q", "main")
        self.state = {"a": "A", "b": "B"}
        self.main_head = _commit(self.seed, self._files(trunk, trunk_extra), "trunk", trunk_delete)
        _git(self.seed, "push", "-q", "origin", "main")
        self.local = home / "dev" / "sample"
        self.local.parent.mkdir(parents=True, exist_ok=True)
        _git(home, "clone", "-q", str(self.origin), str(self.local))
        self.log = home / "rebuild.log"
        self.script = home / "build.py"
        self.script.write_text(_BUILD_SCRIPT, encoding="utf-8")

    def _files(self, change: dict[str, str], extra: Optional[dict[Any, str]] = None) -> dict[Any, str]:
        self.state.update(change)
        files: dict[Any, str] = {"src/a.txt": self.state["a"] + "\n", "src/b.txt": self.state["b"] + "\n",
                                 "dist/bundle.js": _bundle(self.state["a"], self.state["b"], self.mode)}
        return {**files, **(extra or {})}

    def command(self, mode: Optional[str] = None, *extra: str) -> list[str]:
        return [sys.executable, str(self.script), mode or self.mode, str(self.log), *extra]

    def register(self, command: Optional[list[str]]) -> None:
        from factonio.repos import add_repo

        kwargs: dict[str, Any] = {} if command is None else {"generated_rebuild_command": command}
        add_repo("acme/sample", local_path=str(self.local), clone=False, inspect_remote=False, **kwargs)

    def runs(self) -> int:
        return len(self.log.read_text(encoding="utf-8").splitlines()) if self.log.exists() else 0

    def origin_ref(self, branch: str) -> str:
        return _git(self.origin, "rev-parse", f"refs/heads/{branch}")

    def show(self, rev: str, path: str) -> str:
        return _git(self.origin, "show", f"{rev}:{path}")

    def tree(self, rev: str) -> list[bytes]:
        out = subprocess.run(["git", "ls-tree", "-r", "-z", "--name-only", rev], cwd=self.origin,
                             capture_output=True, check=True).stdout
        return sorted(p for p in out.split(b"\0") if p)

    def restack(self, old_base_sha: Optional[str] = None) -> tuple[dict[str, Any], Any]:
        from factonio.repos import restack_pr
        from tests.test_stacked_prs import StackGh, _pr_node

        gh = StackGh({7: _pr_node(7, "feat", self.pr_head, "main")})
        with mock.patch("factonio.repos._run_gh", gh):
            res = restack_pr("acme/sample", 7, old_base_sha=old_base_sha, workstream="acme-sample-t1", card_id="t_orch")
        return res, gh


GENERATED_KEYS = (
    "generated_conflict_files", "generated_only_conflict", "generated_overlapping_files", "generated_rebuilt",
)


@unittest.skipUnless(shutil.which("git"), "git is required")
class TestRestackGeneratedRecovery(unittest.TestCase):
    def setUp(self) -> None:
        from tests.test_stacked_prs import _isolate_tempdir

        _isolate_tempdir(self)

    def _snapshot(self, repo: GenRestackRepo) -> tuple[Any, ...]:
        from tests.test_stacked_prs import _checkout_state, _restack_dirs

        return _checkout_state(repo.local), _restack_dirs()

    def _assert_untouched(self, repo: GenRestackRepo, snap: tuple[Any, ...], gh: Any) -> None:
        from tests.test_stacked_prs import _checkout_state, _restack_dirs, _worktree_count

        self.assertEqual(repo.origin_ref("feat"), repo.pr_head)
        self.assertEqual(_checkout_state(repo.local), snap[0])
        self.assertEqual(_worktree_count(repo.local), 1)
        self.assertEqual(_restack_dirs() - snap[1], set())
        self.assertEqual(gh.edits(), [])

    def _trail(self) -> dict[str, Any]:
        from tests.test_stacked_prs import _trail_rows

        return _trail_rows("restack_change")[0]

    def test_generated_only_conflict_without_command_aborts_cleanly(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            repo = GenRestackRepo(home, pr=[{"a": "A1"}], trunk={"b": "B2"})
            repo.register(None)
            snap = self._snapshot(repo)
            res, gh = repo.restack()
            self.assertFalse(res["ok"])
            self.assertEqual((res["conflict"], res["generated_only_conflict"], res["generated_rebuilt"]),
                             (True, True, False))
            self.assertEqual((res["conflict_files"], res["generated_conflict_files"]),
                             (["dist/bundle.js"], ["dist/bundle.js"]))
            self.assertEqual(res["generated_overlapping_files"], ["dist/bundle.js"])
            self.assertIn("no generated_rebuild_command", res["error"])
            self.assertEqual((res["pushed"], res["verdict_continuous"], res["reverify_required"]), (False, False, True))
            self._assert_untouched(repo, snap, gh)
            row = self._trail()
            self.assertEqual(row["result"], "conflict")
            self.assertEqual({k: row["evidence"][k] for k in GENERATED_KEYS}, {k: res[k] for k in GENERATED_KEYS})

    def test_mixed_conflict_with_command_aborts_without_running_it(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            repo = GenRestackRepo(home, pr=[{"a": "A1", "b": "B1"}], trunk={"b": "B2"})
            repo.register(repo.command())
            snap = self._snapshot(repo)
            res, gh = repo.restack()
            self.assertFalse(res["ok"])
            self.assertEqual((res["conflict"], res["generated_only_conflict"], res["generated_rebuilt"]),
                             (True, False, False))
            self.assertEqual(res["conflict_files"], ["dist/bundle.js", "src/b.txt"])
            self.assertEqual(res["generated_conflict_files"], ["dist/bundle.js"])
            self.assertIn("non-generated files conflict", res["error"])
            self.assertEqual(repo.runs(), 0)
            self._assert_untouched(repo, snap, gh)

    def test_multi_commit_generated_only_conflict_is_rebuilt_and_forces_reverify(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            repo = GenRestackRepo(home, pr=[{"a": "A1"}, {"a": "A2"}], trunk={"b": "B2"})
            repo.register(repo.command())
            snap = self._snapshot(repo)
            res, gh = repo.restack()
            self.assertTrue(res["ok"], res)
            self.assertEqual((res["conflict"], res["generated_only_conflict"], res["generated_rebuilt"]),
                             (False, True, True))
            self.assertEqual(res["generated_conflict_files"], ["dist/bundle.js"])
            self.assertEqual((res["verdict_continuous"], res["reverify_required"], res["pushed"]), (False, True, True))
            new_head = res["new_head_sha"]
            self.assertEqual(repo.origin_ref("feat"), new_head)
            self.assertEqual(_git(repo.origin, "rev-list", "--count", f"{repo.main_head}..{new_head}"), "2")
            self.assertEqual(repo.show(f"{new_head}~1", "dist/bundle.js"), "A1|B2")
            self.assertEqual(repo.show(new_head, "dist/bundle.js"), "A2|B2")
            self.assertEqual(repo.show(new_head, "src/b.txt"), "B2")
            self.assertGreaterEqual(repo.runs(), 2)
            from tests.test_stacked_prs import _checkout_state, _restack_dirs, _worktree_count

            self.assertEqual(_checkout_state(repo.local), snap[0])
            self.assertEqual((_worktree_count(repo.local), _restack_dirs() - snap[1]), (1, set()))
            self.assertEqual(gh.edits(), [])
            row = self._trail()
            self.assertEqual(row["result"], "reverify_required")
            self.assertEqual((row["evidence"]["generated_rebuilt"], row["evidence"]["reverify_required"]), (True, True))

    def test_rebuild_guard_violations_fail_closed(self):
        cases = {
            "fail": "exited 3",
            "stray": "untracked files: ['stray.txt']",
            "ignored": "untracked files: ['cache.junk']",
            "touch-src": "non-generated files: ['src/a.txt']",
            "stage-src": "non-generated files: ['src/c.txt']",
            "stage-rm": "non-generated files: ['src/b.txt']",
            "assume-unchanged": "skip-worktree flags on: ['src/b.txt']",
            "skip-worktree": "skip-worktree flags on: ['src/b.txt']",
        }
        for behavior, message in cases.items():
            with self.subTest(behavior=behavior), isolated_hermes_home(stores=True) as home, _git_env():
                repo = GenRestackRepo(home, pr=[{"a": "A1"}], trunk={"b": "B2"},
                                      trunk_extra={".gitignore": "*.junk\n"})
                repo.register(repo.command(None, behavior))
                snap = self._snapshot(repo)
                res, gh = repo.restack()
                self.assertFalse(res["ok"], res)
                self.assertEqual((res["conflict"], res["generated_only_conflict"], res["generated_rebuilt"]),
                                 (True, True, False))
                self.assertIn(message, res["error"])
                self.assertEqual((res["pushed"], repo.runs()), (False, 1))
                self._assert_untouched(repo, snap, gh)

    def test_self_staging_generator_recovers_conflicts_and_rebuilds_tip(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            repo = GenRestackRepo(home, pr=[{"a": "A1"}, {"a": "A2"}], trunk={"b": "B2"})
            repo.register(repo.command(None, "stage-gen"))
            res, _ = repo.restack()
            self.assertTrue(res["ok"], res)
            self.assertEqual((res["generated_rebuilt"], res["reverify_required"], res["pushed"]), (True, True, True))
            self.assertEqual(repo.show(res["new_head_sha"], "dist/bundle.js"), "A2|B2")
            self.assertEqual(repo.origin_ref("feat"), res["new_head_sha"])
        with isolated_hermes_home(stores=True) as home, _git_env():
            repo = GenRestackRepo(home, pr=[{"a": "A1"}], trunk={"b": "B2"}, mode="multi")
            repo.register(repo.command("multi-v2", "stage-gen"))
            res, _ = repo.restack()
            self.assertTrue(res["ok"], res)
            self.assertEqual((res["generated_rebuilt"], res["reverify_required"], res["pushed"]), (True, True, True))
            head = res["new_head_sha"]
            self.assertEqual(repo.show(head, "dist/bundle.js"), "A1\n.\n.\n.\n.\nB2\n// rebuilt")
            self.assertEqual(_git(repo.origin, "rev-list", "--count", f"{repo.main_head}..{head}"), "1")

    def test_rebuild_command_runs_with_the_minimal_env(self):
        secrets = {"OPENAI_API_KEY": "sk-fake", "ANTHROPIC_API_KEY": "sk-ant-fake", "OPENROUTER_API_KEY": "or-fake",
                   "GH_TOKEN": "ghp_fake", "GITHUB_TOKEN": "ghs_fake", "AWS_SECRET_ACCESS_KEY": "aws-fake",
                   "HERMES_DELEGATED_CHILD_CONTEXT": "1"}
        allowed = {"LC_ALL": "C.UTF-8", "FACTONIO_BASE_REF": "origin/main", "TZ": "UTC"}
        with isolated_hermes_home(stores=True) as home, _git_env(), mock.patch.dict(os.environ, {**secrets, **allowed}):
            repo = GenRestackRepo(home, pr=[{"a": "A1"}], trunk={"b": "B2"})
            repo.register(repo.command(None, "env"))
            res, _ = repo.restack()
            self.assertTrue(res["ok"], res)
            self.assertTrue(res["generated_rebuilt"])
            env = json.loads(Path(f"{repo.log}.env").read_text(encoding="utf-8"))
        self.assertEqual(set(env) & {*secrets, "HERMES_HOME", "HERMES_KANBAN_DB"}, set())
        self.assertLessEqual(allowed.items(), env.items())
        self.assertEqual(env.get("PATH"), os.environ.get("PATH"))

    def test_non_utf8_rebuild_output_is_captured_as_bytes(self):
        from tests.test_stacked_prs import _restack_dirs, _worktree_count

        for extra, ok in ((("noisy",), True), (("noisy", "fail"), False)):
            with self.subTest(extra=extra), isolated_hermes_home(stores=True) as home, _git_env():
                repo = GenRestackRepo(home, pr=[{"a": "A1"}], trunk={"b": "B2"})
                repo.register(repo.command(None, *extra))
                dirs = _restack_dirs()
                res, _ = repo.restack()
                json.dumps(res)
                self.assertEqual((res["ok"], res["pushed"], res["generated_rebuilt"]), (ok, ok, ok), res)
                if not ok:
                    self.assertIn("exited 3: warn \ufffd\ufffd bytes", res["error"])
                    self.assertEqual(repo.origin_ref("feat"), repo.pr_head)
                self.assertEqual((_worktree_count(repo.local), _restack_dirs() - dirs), (1, set()))
                self.assertEqual(self._trail()["result"], "reverify_required" if ok else "conflict")

    def test_clean_rebase_with_generated_overlap_forces_reverify_without_command(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            repo = GenRestackRepo(home, pr=[{"a": "A1"}], trunk={"b": "B2"}, mode="multi")
            repo.register(None)
            res, _ = repo.restack()
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["before_patch_id"], res["after_patch_id"])
            self.assertEqual(res["generated_overlapping_files"], ["dist/bundle.js"])
            self.assertEqual((res["conflict"], res["generated_rebuilt"]), (False, False))
            self.assertEqual((res["verdict_continuous"], res["reverify_required"], res["pushed"]), (False, True, True))
            self.assertEqual(repo.show(res["new_head_sha"], "dist/bundle.js"), "A1\n.\n.\n.\n.\nB2")
            self.assertEqual(self._trail()["result"], "reverify_required")

    def test_clean_rebase_with_generated_overlap_rebuilds_and_amends_tip(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            repo = GenRestackRepo(home, pr=[{"a": "A1"}], trunk={"b": "B2"}, mode="multi")
            repo.register(repo.command("multi-v2"))
            res, _ = repo.restack()
            self.assertTrue(res["ok"], res)
            self.assertEqual((res["generated_rebuilt"], res["verdict_continuous"], res["reverify_required"]),
                             (True, False, True))
            head = res["new_head_sha"]
            self.assertEqual(repo.origin_ref("feat"), head)
            self.assertEqual(_git(repo.origin, "rev-list", "--count", f"{repo.main_head}..{head}"), "1")
            self.assertEqual(repo.show(head, "dist/bundle.js"), "A1\n.\n.\n.\n.\nB2\n// rebuilt")
            self.assertEqual(_git(repo.origin, "log", "-1", "--format=%s", head), "pr 0")

    def test_rebase_dropping_every_pr_commit_never_amends_the_target_commit(self):
        for mode in ("plain", "onto"):
            with self.subTest(mode=mode), isolated_hermes_home(stores=True) as home, _git_env():
                repo = GenRestackRepo(home, pr=[{"a": "A1"}], trunk={"a": "A1", "b": "B2"}, mode="multi")
                repo.register(repo.command("multi-v2"))
                old_base = _git(repo.origin, "rev-parse", f"{repo.main_head}~1") if mode == "onto" else None
                res, _ = repo.restack(old_base)
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["rebase_mode"], mode)
                self.assertEqual(res["generated_overlapping_files"], ["dist/bundle.js"])
                self.assertEqual((res["new_head_sha"], res["generated_rebuilt"]), (repo.main_head, False))
                self.assertEqual((repo.origin_ref("main"), repo.origin_ref("feat")), (repo.main_head, repo.main_head))
                self.assertEqual(repo.runs(), 0)
                ancestry = subprocess.run(["git", "merge-base", "--is-ancestor", "main", "feat"], cwd=repo.origin)
                self.assertEqual(ancestry.returncode, 0)
                self.assertEqual(repo.show(res["new_head_sha"], "dist/bundle.js"), "A1\n.\n.\n.\n.\nB2")

    def test_unresolvable_target_fails_tip_rebuild_closed_without_running_it(self):
        from factonio.repos.restack import _rebuild_at_tip

        with isolated_hermes_home(stores=True) as home, _git_env():
            repo = GenRestackRepo(home, pr=[{"a": "A1"}], trunk={"b": "B2"}, mode="multi")
            result = {"noop": False, "generated_rebuilt": True}
            error = _rebuild_at_tip(repo.local, "origin/missing", repo.command("multi-v2"), {b"dist/bundle.js"}, result)
            self.assertIn("cannot resolve HEAD or the target base", error or "")
            self.assertEqual((result["generated_rebuilt"], repo.runs()), (False, 0))

    def test_clean_rebase_rebuild_without_output_change_keeps_tip(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            repo = GenRestackRepo(home, pr=[{"a": "A1"}], trunk={"b": "B2"}, mode="multi")
            repo.register(repo.command())
            res, _ = repo.restack()
            self.assertTrue(res["ok"], res)
            self.assertEqual(repo.runs(), 1)
            self.assertEqual((res["generated_rebuilt"], res["reverify_required"]), (False, True))

    def test_attribute_lookup_failure_and_step_bound_abort_without_publishing(self):
        from factonio.repos import generated

        with isolated_hermes_home(stores=True) as home, _git_env():
            repo = GenRestackRepo(home, pr=[{"a": "A1"}, {"a": "A2"}], trunk={"b": "B2"})
            repo.register(repo.command())
            snap = self._snapshot(repo)
            with mock.patch.object(generated, "classify_generated_paths", return_value=(set(), False)):
                res, gh = repo.restack()
            self.assertFalse(res["ok"])
            self.assertEqual((res["conflict"], res["generated_only_conflict"], res["generated_overlap_checked"]),
                             (True, False, False))
            self.assertIn(".gitattributes inspection", res["error"])
            self.assertEqual(repo.runs(), 0)
            self._assert_untouched(repo, snap, gh)

            with mock.patch.object(generated, "MAX_REBUILD_STEPS", 1):
                res, gh = repo.restack()
            self.assertFalse(res["ok"])
            self.assertEqual((res["conflict"], res["generated_only_conflict"], res["generated_rebuilt"]),
                             (True, True, False))
            self.assertIn("exceeded 1 replayed commits", res["error"])
            self._assert_untouched(repo, snap, gh)

    def test_tip_rebuild_failure_fails_closed_without_push(self):
        for behavior in ("fail", "touch-src", "stray", "stage-src", "commit", "ignored", "stage-rm",
                         "assume-unchanged", "skip-worktree"):
            with self.subTest(behavior=behavior), isolated_hermes_home(stores=True) as home, _git_env():
                repo = GenRestackRepo(home, pr=[{"a": "A1"}], trunk={"b": "B2"}, mode="multi",
                                      trunk_extra={".gitignore": "*.junk\n"})
                repo.register(repo.command(None, behavior))
                snap = self._snapshot(repo)
                res, gh = repo.restack()
                self.assertFalse(res["ok"], res)
                self.assertFalse(res["conflict"])
                self.assertIn("rebased tip failed closed", res["error"])
                self.assertEqual((res["pushed"], res["generated_rebuilt"]), (False, False))
                self._assert_untouched(repo, snap, gh)
                self.assertEqual(self._trail()["result"], "error")

    def test_disjoint_restack_stays_continuous_and_never_runs_command(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            repo = GenRestackRepo(home, pr=[{"a": "A1"}], trunk={}, mode="multi", trunk_extra={"u.txt": "x\n"})
            repo.register(repo.command())
            res, _ = repo.restack()
            self.assertTrue(res["ok"], res)
            self.assertEqual((res["generated_overlapping_files"], res["generated_overlap_checked"]), ([], True))
            self.assertEqual(res["before_patch_id"], res["after_patch_id"])
            self.assertEqual((res["verdict_continuous"], res["reverify_required"]), (True, False))
            self.assertEqual(repo.runs(), 0)

    def test_non_utf8_generated_conflict_paths_are_reported_as_display_strings(self):
        weird = b"dist/sp ace\xff.js"
        with isolated_hermes_home(stores=True) as home, _git_env():
            repo = GenRestackRepo(home, pr=[{"a": "A1"}], trunk={"b": "B2"}, pr_extra={weird: "pr\n"},
                                  trunk_extra={weird: "trunk\n"})
            repo.register(None)
            res, _ = repo.restack()
            self.assertFalse(res["ok"])
            self.assertTrue(res["generated_only_conflict"])
            shown = weird.decode("utf-8", "replace")
            self.assertEqual(res["generated_conflict_files"], sorted(["dist/bundle.js", shown]))
            self.assertIn(shown, res["generated_overlapping_files"])
            json.dumps(res)

    def _du_repo(self, home: Path, *extra: str, weird: Optional[bytes] = None) -> GenRestackRepo:
        """`main` deletes generated `dist/bundle.js` (and `weird`) that PR #7 modifies: a ``DU`` conflict."""
        paths: tuple[Any, ...] = ("dist/bundle.js",) + ((weird,) if weird else ())
        repo = GenRestackRepo(home, pr=[{"a": "A1"}], trunk={"b": "B2"}, trunk_extra={".gitignore": "*.junk\n"},
                              base_extra={weird: "v1\n"} if weird else None,
                              pr_extra={weird: "pr\n"} if weird else None, trunk_delete=paths)
        repo.register(repo.command(None, *extra))
        return repo

    def test_modify_delete_generated_conflict_is_regenerated(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            repo = self._du_repo(home)
            self.assertNotIn(b"dist/bundle.js", repo.tree(repo.main_head))
            snap = self._snapshot(repo)
            res, gh = repo.restack()
            self.assertTrue(res["ok"], res)
            self.assertEqual((res["conflict"], res["generated_only_conflict"], res["generated_rebuilt"]),
                             (False, True, True))
            self.assertEqual(res["generated_conflict_files"], ["dist/bundle.js"])
            self.assertEqual((res["verdict_continuous"], res["reverify_required"], res["pushed"]), (False, True, True))
            head = res["new_head_sha"]
            self.assertEqual(repo.origin_ref("feat"), head)
            self.assertEqual(_git(repo.origin, "rev-list", "--count", f"{repo.main_head}..{head}"), "1")
            self.assertEqual(repo.show(head, "dist/bundle.js"), "A1|B2")
            self.assertEqual((repo.show(head, "src/a.txt"), repo.show(head, "src/b.txt")), ("A1", "B2"))
            from tests.test_stacked_prs import _checkout_state, _restack_dirs, _worktree_count

            self.assertEqual(_checkout_state(repo.local), snap[0])
            self.assertEqual((_worktree_count(repo.local), _restack_dirs() - snap[1]), (1, set()))
            self.assertEqual(self._trail()["result"], "reverify_required")

    def test_modify_delete_generated_conflict_can_stay_deleted(self):
        with isolated_hermes_home(stores=True) as home, _git_env():
            repo = self._du_repo(home, "no-bundle")
            res, _ = repo.restack()
            self.assertTrue(res["ok"], res)
            self.assertEqual((res["generated_only_conflict"], res["reverify_required"], res["verdict_continuous"]),
                             (True, True, False))
            head = res["new_head_sha"]
            self.assertEqual(repo.origin_ref("feat"), head)
            self.assertNotIn(b"dist/bundle.js", repo.tree(head))
            self.assertEqual(repo.show(head, "src/a.txt"), "A1")

    def test_modify_delete_generated_conflict_guard_violations_fail_closed(self):
        cases = {
            "stray": "untracked files: ['stray.txt']",
            "ignored": "untracked files: ['cache.junk']",
            "dist-stray": "untracked files: ['dist/extra.js']",
            "touch-src": "non-generated files: ['src/a.txt']",
            "stage-src": "non-generated files: ['src/c.txt']",
            "skip-worktree": "skip-worktree flags on: ['src/b.txt']",
        }
        for behavior, message in cases.items():
            with self.subTest(behavior=behavior), isolated_hermes_home(stores=True) as home, _git_env():
                repo = self._du_repo(home, behavior)
                snap = self._snapshot(repo)
                res, gh = repo.restack()
                self.assertFalse(res["ok"], res)
                self.assertEqual((res["conflict"], res["generated_only_conflict"], res["generated_rebuilt"]),
                                 (True, True, False))
                self.assertIn(message, res["error"])
                self.assertEqual((res["pushed"], repo.runs()), (False, 1))
                self._assert_untouched(repo, snap, gh)

    def test_non_utf8_modify_delete_generated_conflict_paths(self):
        weird = b"dist/sp ace\xff.js"
        for extra, present in ((("weird",), True), ((), False)):
            with self.subTest(extra=extra), isolated_hermes_home(stores=True) as home, _git_env():
                repo = self._du_repo(home, *extra, weird=weird)
                res, _ = repo.restack()
                json.dumps(res)
                self.assertTrue(res["ok"], res)
                shown = weird.decode("utf-8", "replace")
                self.assertEqual(res["generated_conflict_files"], sorted(["dist/bundle.js", shown]))
                self.assertEqual((res["generated_only_conflict"], res["reverify_required"]), (True, True))
                tree = repo.tree(res["new_head_sha"])
                self.assertEqual(weird in tree, present)
                self.assertIn(b"dist/bundle.js", tree)

    def test_split_by_ours_stage(self):
        from factonio.repos.generated import split_by_ours_stage

        oid = b"0" * 40
        stdout = b"".join(b"100644 " + oid + b" " + s + b"\t" + p + b"\0" for s, p in (
            (b"0", b"src/a.txt"), (b"1", b"dist/du.js"), (b"3", b"dist/du.js"),
            (b"1", b"dist/uu\xff.js"), (b"2", b"dist/uu\xff.js"), (b"3", b"dist/uu\xff.js"),
        ))
        conflicts = {b"dist/du.js", b"dist/uu\xff.js"}
        self.assertEqual(split_by_ours_stage(stdout, conflicts), ({b"dist/uu\xff.js"}, {b"dist/du.js"}))
        self.assertEqual(split_by_ours_stage(b"", conflicts), (set(), conflicts))
        for bad in (stdout[:-1], stdout.decode("latin-1"), None, b"100644 x 9\tp\0"):
            self.assertIsNone(split_by_ours_stage(bad, conflicts))

    def test_invalid_persisted_command_refuses_before_rebasing(self):
        from factonio.config.config import list_repos, save_settings

        with isolated_hermes_home(stores=True) as home, _git_env():
            repo = GenRestackRepo(home, pr=[{"a": "A1"}], trunk={"b": "B2"})
            repo.register(None)
            repos = list_repos()
            repos["acme-sample"]["generated_rebuild_command"] = "python3 build.py"
            save_settings({"repos": repos})
            snap = self._snapshot(repo)
            res, gh = repo.restack()
            self.assertFalse(res["ok"])
            self.assertIn("generated_rebuild_command", res["error"])
            self.assertNotIn("temp_worktree", res)
            self._assert_untouched(repo, snap, gh)


class TestRestackGeneratedPrint(unittest.TestCase):
    def test_print_restack_one_reports_generated_status(self):
        from factonio.entrypoints.commands import _print_restack_one

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            _print_restack_one({"ok": True, "verdict_continuous": False, "generated_conflict_files": ["dist/a.js"],
                                "generated_only_conflict": True, "generated_overlapping_files": ["dist/a.js"],
                                "generated_rebuilt": True})
            _print_restack_one({"ok": False, "conflict": True, "conflict_files": ["dist/a.js", "x"],
                                "generated_conflict_files": ["dist/a.js"], "generated_only_conflict": False})
        text = out.getvalue()
        self.assertIn("REVERIFY:", text)
        self.assertIn("  Generated conflict (generated-only): dist/a.js", text)
        self.assertIn("  Generated overlap (re-verify): dist/a.js", text)
        self.assertIn("rebuilt with generated_rebuild_command", text)
        self.assertIn("  Generated conflict (mixed): dist/a.js", text)


if __name__ == "__main__":
    unittest.main()
