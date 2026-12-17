"""Skill portability lint (`eval_skills.portability_findings` and `eval portability`): forge- and language-specific
wording in bundled skills. `tests/test_eval_skills.py` is LOC-ratcheted, so the new action's suite lives here."""

from __future__ import annotations

import argparse
import contextlib
import importlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests._env import PLUGIN_ROOT

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

eval_skills = importlib.import_module("factonio.evals.eval_skills")


def _rules(text: str) -> list[tuple[str, int]]:
    return [(f["rule"], f["line"]) for f in eval_skills.portability_findings(text)]


class TestGithubOnly(unittest.TestCase):
    def test_every_listed_gh_subcommand_without_a_forge_name_is_flagged(self):
        for sub in ("pr", "run", "api", "repo", "issue", "auth", "release", "workflow"):
            self.assertEqual(_rules(f"Run `gh {sub} list` now."), [("github_only", 1)], sub)
            self.assertEqual(_rules(f"GH_HOST=x gh  {sub} view"), [("github_only", 1)], sub)

    def test_other_gh_words_and_lookalikes_are_not_invocations(self):
        for text in ("gh extension install x", "high pr view", "sigh pr list", "ugh run it",
                     "a-gh pr list", "x.gh pr list", "gh prune", "gh apis", "`gh`", "GH pr list"):
            self.assertEqual(_rules(text), [], text)

    def test_a_forge_name_on_the_same_line_exempts_it(self):
        for name in ("glab", "GitLab", "gitlab", "GitHub", "github", "GITHUB", "forge", "Forge", "forges",
                     "GitHub's", "forge_snippet", "github.com"):
            self.assertEqual(_rules(f"`gh pr list` ({name})"), [], name)

    def test_substrings_of_unrelated_words_do_not_exempt(self):
        for word in ("forget", "forgery", "githubber", "myglab", "glabs", "gitlabs", "reforge"):
            self.assertEqual(_rules(f"`gh pr list` ({word})"), [("github_only", 1)], word)

    def test_exemption_is_line_scoped_outside_fences(self):
        self.assertEqual(_rules("GitHub only.\n`gh pr view 1`\nGitLab later."), [("github_only", 2)])


class TestPythonOnly(unittest.TestCase):
    def test_python_specific_runners_are_flagged(self):
        for text in ("run pytest", "pytest -q", "python3 -m unittest tests/x.py", "python3 -m pytest -q",
                     "python3  -m  pytest", "python3 tools/check.py", "`pytest`"):
            self.assertEqual(_rules(text), [("python_only", 1)], text)

    def test_other_python_invocations_are_not_flagged(self):
        for text in ("python3 -m compileall -q .", "python3 -S tools/eval_skills.py", "mypytest", "xpytest",
                     "pytestify", "python3 -m unittestx", "python3 tool/x.py", "python3.12 -m compileall",
                     "cpython3 tools/x.py", "my-pytest"):
            self.assertEqual(_rules(text), [], text)

    def test_example_labels_and_non_python_runners_exempt_the_line(self):
        for label in ("e.g.", "E.g.", "for example", "For example", "Factonio's own", "npm", "bun", "cargo",
                      "go test", "mvn", "gradle", "dotnet"):
            self.assertEqual(_rules(f"run pytest -q ({label})"), [], label)

    def test_lookalike_labels_do_not_exempt(self):
        for word in ("eg", "e.g", "bundle", "npmx", "cargos", "ago test", "go tests", "mvnw", "gradlew",
                     "for examples", "Factonio's ownership", "Example", "examples :", "Counterexample:",
                     "examplesx:", "my_example:"):
            self.assertEqual(_rules(f"run pytest -q ({word})"), [("python_only", 1)], word)

    def test_explicit_example_labels_exempt_the_line(self):
        for text in ("Example: pytest -q", "Examples: python3 -m unittest", "EXAMPLE: python3 tools/check.py",
                     "- example: `pytest`", "pytest -q (Example:)"):
            self.assertEqual(_rules(text), [], text)
        self.assertEqual(_rules("Example: pytest -q\npytest -q\npython3 tools/check.py"),
                         [("python_only", 2), ("python_only", 3)])

    def test_both_rules_report_separately_on_one_line(self):
        self.assertEqual(_rules("gh run view 1 && pytest"), [("github_only", 1), ("python_only", 1)])
        self.assertEqual(_rules("gh run view 1 && pytest (GitHub)"), [("python_only", 1)])
        self.assertEqual(_rules("gh run view 1 && pytest (e.g.)"), [("github_only", 1)])


class TestFencedScope(unittest.TestCase):
    def test_the_line_before_the_fence_exempts_the_block(self):
        text = "On GitHub, e.g.:\n\n\n```bash\ngh pr create\npytest -q\n```\ngh pr view\n"
        self.assertEqual(_rules(text), [("github_only", 8)])

    def test_any_block_line_exempts_every_block_line(self):
        text = "Run:\n```sh\ngh pr create\nglab mr create\npytest\nnpm test\n```\n"
        self.assertEqual(_rules(text), [])

    def test_an_example_label_before_the_fence_exempts_python_in_the_block(self):
        text = "Example:\n\n```sh\npython3 tools/check.py\npytest -q\n```\npython3 tools/check.py\n"
        self.assertEqual(_rules(text), [("python_only", 7)])
        self.assertEqual(_rules("Examples:\n```\ngh pr list\npython3 -m unittest\n```\n"), [("github_only", 3)])
        self.assertEqual(_rules("Example:\nProse.\n```sh\npython3 tools/check.py\n```\n"), [("python_only", 4)])

    def test_an_example_label_inside_a_fence_exempts_only_its_own_line(self):
        text = "```sh\nExample: python3 tools/demo.py\npytest -q\n```\n"
        self.assertEqual(_rules(text), [("python_only", 3)])
        self.assertEqual(_rules("Example:\n" + text), [])
        self.assertEqual(_rules("```\nExample: x\ngh pr list\npytest\n```\n"), [("github_only", 3), ("python_only", 4)])

    def test_only_the_nearest_non_blank_line_before_the_fence_counts(self):
        text = "GitHub e.g.\nUnrelated prose.\n\n```\ngh pr list\npytest\n```\n"
        self.assertEqual(_rules(text), [("github_only", 5), ("python_only", 6)])

    def test_text_after_the_block_and_other_blocks_never_exempt(self):
        text = "```\ngh pr list\n```\nGitHub\n```\nglab mr list\n```\n"
        self.assertEqual(_rules(text), [("github_only", 2)])

    def test_back_to_back_blocks_see_the_previous_closing_fence(self):
        text = "GitHub:\n```\nx\n```\n```\ngh pr list\n```\n"
        self.assertEqual(_rules(text), [("github_only", 6)])

    def test_an_unclosed_fence_runs_to_the_end(self):
        self.assertEqual(_rules("Intro\n```\ngh pr list\n\nGitHub tail"), [])
        self.assertEqual(_rules("```\ngh pr list"), [("github_only", 2)])

    def test_fence_kinds_and_lengths_must_match_to_close(self):
        self.assertEqual(_rules("````\n```\ngh pr list\n````\nGitHub"), [("github_only", 3)])
        self.assertEqual(_rules("~~~\n```\ngh pr list\n~~~\nGitHub"), [("github_only", 3)])
        self.assertEqual(_rules("```\n~~~\nGitHub\n```\ngh pr list"), [("github_only", 5)])
        self.assertEqual(_rules("```\ngh pr list\n``` trailing\nGitHub\n"), [])
        self.assertEqual(_rules("    ```\ngh pr list\n    ```\nGitHub"), [("github_only", 2)])

    def test_backtick_info_strings_with_a_backtick_do_not_open_a_fence(self):
        self.assertEqual(_rules("```gh pr list```\ngh pr view 1\nGitHub"), [("github_only", 1), ("github_only", 2)])
        self.assertEqual(_rules("~~~ a`b\ngh pr view 1\nGitHub"), [])
        self.assertEqual(_rules("```` \ngh pr view 1\nGitHub"), [])

    def test_fence_lines_themselves_are_scoped_to_their_block(self):
        self.assertEqual(_rules("GitHub:\n```gh pr list\nx\n```"), [])


class TestFindingShape(unittest.TestCase):
    def test_finding_fields_and_one_based_lines(self):
        long_line = "   gh pr list " + "x" * 300
        found = eval_skills.portability_findings("\n\n" + long_line + "\n")
        self.assertEqual([sorted(f) for f in found], [["line", "rule", "text"]])
        self.assertEqual((found[0]["rule"], found[0]["line"]), ("github_only", 3))
        self.assertEqual(found[0]["text"], long_line.strip()[:200])
        self.assertEqual(len(found[0]["text"]), 200)

    def test_clean_and_empty_texts_have_no_findings(self):
        self.assertEqual(eval_skills.portability_findings(""), [])
        self.assertEqual(eval_skills.portability_findings("Use `glab mr list` or `npm test`."), [])

    def test_non_string_text_raises(self):
        for bad in (None, b"gh pr list", ["gh pr list"]):
            with self.assertRaisesRegex(ValueError, "skill text must be a string"):
                eval_skills.portability_findings(bad)

    def test_pinned_contract_phrases_are_never_flagged(self):
        phrases = [p for checks in eval_skills._SKILL_CONTRACTS.values() for _, _, ps in checks for p in ps]
        self.assertGreater(len(phrases), 30)
        self.assertEqual([p for p in phrases if eval_skills.portability_findings(p)], [])

    def test_every_bundled_skill_and_reference_is_portable(self):
        files = sorted((PLUGIN_ROOT / "skills").rglob("*.md"))
        self.assertEqual(len([f for f in files if f.name == "SKILL.md"]), 10)
        self.assertGreater(len(files), 8)
        found = {f.relative_to(PLUGIN_ROOT).as_posix(): eval_skills.portability_findings(f.read_text(encoding="utf-8"))
                 for f in files}
        self.assertEqual({k: v for k, v in found.items() if v}, {})


class TestReportParserDocs(unittest.TestCase):
    def test_public_docs_name_every_built_in_report_parser(self):
        from factonio.foundation.registries import REPORT_PARSER_REGISTRY

        names = sorted(REPORT_PARSER_REGISTRY.ids())
        self.assertEqual(names, ["cobertura", "code_health", "coverage_py", "flag_audit", "jacoco", "journey_perf",
                                 "junit", "lcov", "mutation_v2", "otel_traces", "sarif"])
        for doc in ("docs/ARCHITECTURE.md", "SECURITY.md", "docs/THREAT_MODEL.md"):
            text = (PLUGIN_ROOT / doc).read_text(encoding="utf-8")
            for name in names:
                self.assertIn(f"`{name}`", text, f"{doc} must name report parser {name}")


class TestPortabilityCli(unittest.TestCase):
    def _run(self, *argv: str) -> tuple[int, str, str]:
        parser = argparse.ArgumentParser()
        eval_skills.add_eval_arguments(parser)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = eval_skills.run_eval_cli(parser.parse_args(["portability", *argv]))
        return code, out.getvalue(), err.getvalue()

    def _tree(self, root: Path) -> None:
        (root / "b" / "references").mkdir(parents=True)
        (root / "a").mkdir()
        (root / "a" / "SKILL.md").write_text("Use `glab mr list`.\n", encoding="utf-8")
        (root / "b" / "SKILL.md").write_text("ok\n\nRun `gh pr view 1`.\n", encoding="utf-8")
        (root / "b" / "references" / "ref.md").write_text("```\npytest -q\n```\n", encoding="utf-8")
        (root / "b" / "notes.txt").write_text("gh pr list\n", encoding="utf-8")

    def test_json_findings_cover_every_markdown_file_recursively_in_sorted_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            code, out, _ = self._run(str(root), "--json")
            res = json.loads(out)
            self.assertEqual(code, 1)
            self.assertEqual((res["action"], res["ok"], res["clean"]), ("portability", True, False))
            self.assertEqual(res["files"], [str(root / "a" / "SKILL.md"), str(root / "b" / "SKILL.md"),
                                            str(root / "b" / "references" / "ref.md")])
            self.assertEqual(res["findings"], [
                {"path": str(root / "b" / "SKILL.md"), "rule": "github_only", "line": 3, "text": "Run `gh pr view 1`."},
                {"path": str(root / "b" / "references" / "ref.md"), "rule": "python_only", "line": 2,
                 "text": "pytest -q"},
            ])

    def test_clean_inputs_exit_zero_and_explicit_files_are_scanned_as_given(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            code, out, _ = self._run(str(root / "a"), "--json")
            self.assertEqual((code, json.loads(out)["clean"], json.loads(out)["findings"]), (0, True, []))
            code, out, _ = self._run(str(root / "b" / "notes.txt"))
            self.assertEqual(code, 1)
            self.assertEqual(out.splitlines(), [f"{root / 'b' / 'notes.txt'}:1: [github_only] gh pr list",
                                                "NOT PORTABLE: 1 finding(s) in 1 file(s)"])
            code, out, _ = self._run(str(root / "a"), str(root / "a" / "SKILL.md"))
            self.assertEqual((code, out.strip()), (0, "PORTABLE in 2 file(s)"))

    def test_missing_unreadable_and_empty_inputs_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "empty").mkdir()
            (root / "bad.md").write_bytes(b"\xff\xfe gh pr list")
            for arg, needle in ((str(root / "nope"), "input file not found"),
                                (str(root / "empty"), "no *.md files under directory"),
                                (str(root / "bad.md"), "codec")):
                code, out, _ = self._run(arg, "--json")
                res = json.loads(out)
                self.assertEqual((code, res["ok"], res["action"]), (1, False, "portability"), arg)
                self.assertIn(needle, res["error"])
            code, out, err = self._run(str(root / "nope"))
            self.assertEqual((code, out), (1, ""))
            self.assertIn("Error: input file not found", err)

    def test_standalone_tool_passes_on_bundled_skills_stdlib_only(self):
        proc = subprocess.run([sys.executable, "-S", str(PLUGIN_ROOT / "tools" / "eval_skills.py"), "portability",
                               "skills", "--json"], cwd=PLUGIN_ROOT, capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        res = json.loads(proc.stdout)
        self.assertEqual((res["clean"], res["findings"]), (True, []))
        self.assertEqual(sum(1 for f in res["files"] if f.endswith("/SKILL.md")), 10)


if __name__ == "__main__":
    unittest.main()
