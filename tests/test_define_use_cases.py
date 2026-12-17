"""The Define handoff gate's `use_cases_missing` check: `spec.md` and `acceptance.md` each need a plain-text `## Goals and
acceptance criteria` (no fence, `<` or `&` from the top of the file to its end) with at least one complete one-line
`USE_CASE_SHAPE` entry under a `Use cases` heading."""

from __future__ import annotations

import contextlib
import os
import sys
import unittest
from pathlib import Path
from typing import Any

from tests._env import PLUGIN_ROOT, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.orchestrator import define_guardrails as dg  # noqa: E402  (path set above)
from factonio.verification.use_cases import USE_CASE_SHAPE, has_use_cases  # noqa: E402  (path set above)

GOALS = "## Goals and acceptance criteria\n- [ ] x\n"
CASE = "- Starting state: s. Action: a. Expected: e.\n"
COMPLETE = f"# T\n\n{GOALS}### Use cases\n{CASE}\n## Non-goals\n- n\n"
DAG = "\n## Task DAG\n1. `unit-a`: x (depends on: none)\n"


def _card(mode: str = "feature") -> dg.DefineCard:
    p = Path("/w")
    spec_mode = mode != "investigate"
    return dg.DefineCard(
        card_id="t_x", workstream="ws", mode=mode, arena=False, factory=True, workspace=None, scratch=p,
        spec_path=p / "spec.md" if spec_mode else None, acceptance_path=p / "acceptance.md" if spec_mode else None,
        scenario_dir=p / "holdout" if spec_mode else None, report_path=None if spec_mode else p / "report.md")


def _failures(spec: str, acceptance: str, mode: str = "feature") -> list[str]:
    state = dg.HandoffState(spec_text=spec + DAG, acceptance_text=acceptance, report_ok=True,
                            scenario_entries=(("s1.md", "file"),))
    return list(dg.define_handoff_failures(_card(mode), state))


FENCED_EXAMPLE = f"### Use cases\n{CASE}"
REFUSED = {
    "indented siblings, one label each": "### Use cases\n  - Starting state: s.\n  - Action: a.\n  - Expected: e.\n",
    "indented complete entry": f"### Use cases\n  {CASE}",
    "nested labels under a bullet": "### Use cases\n- First\n  - Starting state: s\n  - Action: a\n  - Expected: e\n",
    "backtick fenced example only": f"```markdown\n{FENCED_EXAMPLE}```\n",
    "tilde fenced example only": f"~~~\n{FENCED_EXAMPLE}~~~\n",
    "unclosed fence": f"```\n{FENCED_EXAMPLE}",
    "fence inside the use cases": f"### Use cases\n```\n{CASE}```\n",
    "html comment only": f"<!--\n{FENCED_EXAMPLE}-->\n",
    "level-two heading": f"## Use cases\n{CASE}",
    "level-seven heading": f"####### Use cases\n{CASE}",
    "heading in another case": f"### use cases\n{CASE}",
    "entry under a sub-heading": f"### Use cases\n#### Login\n{CASE}",
    "empty heading": "### Use cases\n\n",
    "missing label": "### Use cases\n- Starting state: s. Expected: e.\n",
    "misordered labels": "### Use cases\n- Action: a. Starting state: s. Expected: e.\n",
    "duplicated label": "### Use cases\n- Starting state: s. Action: a. Action: b. Expected: e.\n",
    "duplicated label in another case": "### Use cases\n- Starting state: s. Action: a. action: b. Expected: e.\n",
    "empty label value": "### Use cases\n- Starting state: . Action: a. Expected: e.\n",
    "label quoted in code only": "### Use cases\n- Starting state: s. `Action:` a. Expected: e.\n",
    "labels in lower case": "### Use cases\n- starting state: s. action: a. expected: e.\n",
    "labels in upper case": "### Use cases\n- STARTING STATE: s. ACTION: a. EXPECTED: e.\n",
    "star bullet": "### Use cases\n* Starting state: s. Action: a. Expected: e.\n",
    "unlabelled prose": "### Use cases\nStarting state, Action, Expected\n",
    "label repeated inside backticks": "### Use cases\n- Starting state: no `Action:` yet. Action: a. Expected: e.\n",
    "fenced example beside a real entry": f"```\n{FENCED_EXAMPLE}```\n### Use cases\n{CASE}",
    "comment opener inside a fence hides its close": f"```\n<!--\n```\n-->\n```\n{FENCED_EXAMPLE}#### x\n```\n",
    "closed fence holding a comment opener": f"### Use cases\n{CASE}```\n<!-- sample\n```\n",
    "comment opener before a valid entry": f"<!-- sample\n### Use cases\n{CASE}",
    "whitespace-only value": "### Use cases\n- Starting state: s. Action: \t  Expected: e.\n",
    "punctuation-only value": "### Use cases\n- Starting state: ... Action: a. Expected: e.\n",
    "whitespace and punctuation value": "### Use cases\n- Starting state: s. Action: \u00a0-- Expected: e.\n",
    "ampersand in a checkbox": f"- [ ] R&D\n### Use cases\n{CASE}",
    "less-than in a value": "### Use cases\n- Starting state: n < 3. Action: a. Expected: e.\n",
    "line separator inside the heading": f"### Use cases\u2028{CASE}",
    "hash glued to the heading title": f"### Use cases#\n{CASE}",
    "every entry incomplete": "### Use cases\n- Starting state: s. Expected: e.\n- Action: a. Starting state: s. Expected: e.\n",
    "label repeated inside a value": "### Use cases\n- Starting state: no Action: yet. Action: a. Expected: e.\n",
    "entry split over two lines": "### Use cases\n- Starting state: s. Action: a.\n  Expected: e.\n",
    "complete entries only under an empty-titled heading": f"### Use cases\n\n### ###\n{CASE}",
    "setext Use cases heading": f"Use cases\n---------\n{CASE}",
    "setext level-one Use cases heading": f"Use cases\n=========\n{CASE}",
    "prose underlined like a setext heading": f"### Use cases\nOther\n---\n{CASE}",
    **{f"entry after the empty heading {empty!r}": f"### Use cases\n\n{empty}\n{CASE}"
       for empty in ("### ", "###", "#### #", "######", "##")},
    **{f"value {value!r}": f"### Use cases\n- Starting state: {value}. Action: a. Expected: e.\n"
       for value in ("&nbsp;", "&#32;", "&#x20;", "<span></span>", "<br>")},
}
UNCLOSED_HTML = {tag: f"# T\n\n<{tag}>\n{GOALS}### Use cases\n{CASE}" for tag in ("script", "style", "pre", "textarea")}
ACCEPTED = {
    "one entry": f"### Use cases\n{CASE}",
    "two entries with blank lines": f"### Use cases\n\n{CASE}\n{CASE}\n",
    "per-Unit level-four headings": f"### Unit 1 `a`\n- [ ] y\n#### Use cases\n{CASE}### Unit 2 `b`\n#### Use cases\n{CASE}",
    "backticks in a value": "### Use cases\n- Starting state: s. Action: `kanban_complete`. Expected: e.\n",
    "trailing spaces and CRLF": f"### Use cases  \r\n{CASE.rstrip()}  \r\n",
    "closing hashes": f"### Use cases ###\n{CASE}",
    "closing hashes and trailing spaces at level four": f"#### Use cases #  \n{CASE}",
    "complete entry before an incomplete one": f"### Use cases\n{CASE}- Starting state: s. Expected: e.\n",
    "incomplete entry before a complete one": f"### Use cases\n- Starting state: s. Expected: e.\n{CASE}",
    "complete entry beside an indented line and prose": f"### Use cases\nNotes first.\n{CASE}  - Starting state: s.\n",
    "an empty block beside a complete one": f"#### Use cases\n### Unit 2\n#### Use cases\n{CASE}",
    "blank-separated --- before the entry": f"### Use cases\n\n---\n\n{CASE}",
    "blank-separated --- after the entry": f"### Use cases\n{CASE}\n---\n\n",
    "blank-separated === before the entry": f"### Use cases\n\n===\n\n{CASE}",
    "tab-separated heading": f"###\tUse cases\n{CASE}",
    "indented heading": f"  ### Use cases\n{CASE}",
    "one-space indented heading": f" ### Use cases\n{CASE}",
    "three-space indented heading": f"   ### Use cases\n{CASE}",
    "two spaces after the hashes": f"###  Use cases\n{CASE}",
}


class TestUseCasesCheck(unittest.TestCase):
    def test_missing_acceptance_use_cases_names_acceptance_only(self):
        failures = _failures(COMPLETE, f"# A\n\n{GOALS}\n## Non-goals\n- n\n")
        self.assertEqual(len(failures), 1)
        self.assertTrue(failures[0].startswith("use_cases_missing: acceptance.md needs"), failures[0])
        self.assertIn(f"`{USE_CASE_SHAPE}`", failures[0])
        self.assertNotIn("/", failures[0])

    def test_complete_use_cases_in_both_files_pass(self):
        self.assertEqual(_failures(COMPLETE, COMPLETE), [])

    def test_missing_spec_use_cases_names_spec_only(self):
        self.assertEqual([f.split(" needs")[0] for f in _failures(f"# T\n\n{GOALS}", COMPLETE)],
                         ["use_cases_missing: spec.md"])

    def test_every_other_shape_is_refused_with_the_expected_shape(self):
        for name, body in REFUSED.items():
            with self.subTest(name):
                text = f"# T\n\n{GOALS}{body}\n## Non-goals\n- n\n"
                self.assertFalse(has_use_cases(text))
                failures = _failures(text, text)
                self.assertEqual([f.split(" needs")[0] for f in failures],
                                 ["use_cases_missing: spec.md", "use_cases_missing: acceptance.md"])
                self.assertTrue(all(USE_CASE_SHAPE in f and "plain text" in f for f in failures), failures)

    def test_unclosed_html_block_around_goals_is_refused(self):
        for tag, text in UNCLOSED_HTML.items():
            with self.subTest(tag):
                self.assertFalse(has_use_cases(text))

    def test_fence_html_and_entities_after_goals_are_ignored(self):
        self.assertTrue(has_use_cases(COMPLETE + "## Technical approach\n```\n<!-- a & b\n```\n<br> &amp;\n"))

    def test_the_documented_shape_passes(self):
        for name, body in ACCEPTED.items():
            with self.subTest(name):
                self.assertTrue(has_use_cases(f"# T\n\n{GOALS}{body}\n## Non-goals\n- n\n"))

    def test_heading_must_sit_inside_goals(self):
        for text in (f"# T\n\n{GOALS}\n## Non-goals\n### Use cases\n{CASE}", f"# T\n\n### Use cases\n{CASE}",
                     f"# T\n\n## Goals\n### Use cases\n{CASE}",
                     f"# T\n\n```\n{GOALS}```\n### Use cases\n{CASE}", COMPLETE.replace("## Goals", "### Goals")):
            with self.subTest(text=text):
                self.assertFalse(has_use_cases(text))

    def test_setext_headings_and_thematic_breaks_follow_commonmark(self):
        setext_goals = f"# T\n\nGoals and acceptance criteria\n{{}}\n- [ ] x\n### Use cases\n{CASE}"
        for underline, ok in (("---", True), ("-----------------------------", True), ("===", False)):
            with self.subTest(setext_goals=underline):
                self.assertEqual(has_use_cases(setext_goals.format(underline)), ok)
        for rule in ("---", "===", "- - -", "***", "___"):
            with self.subTest(break_after_entry=rule):
                forbidden = f"# T\n\n{GOALS}### Use cases\n{CASE}\n{rule}\n\n- [ ] a < b & c\n"
                self.assertEqual([f.split(" needs")[0] for f in _failures(forbidden, forbidden)],
                                 ["use_cases_missing: spec.md", "use_cases_missing: acceptance.md"])
                valid = f"# T\n\n{GOALS}### Use cases\n\n{rule}\n\n{CASE}\n{rule}\n\n## Non-goals\n<b> &\n"
                self.assertEqual(_failures(valid, valid), [])
        underlined = f"# T\n\n{GOALS}### Use cases\n{CASE}\nNotes\n---\n- [ ] a < b & c\n"
        self.assertTrue(has_use_cases(underlined))
        self.assertFalse(has_use_cases(underlined.replace("Notes\n---", "Notes\n\n---")))

    def test_hash_lines_end_goals_as_commonmark_says(self):
        for end in ("##", "## ", "#", "##\tNotes", "  ## Notes", " ## Notes", "   ## Notes", "##  Notes", "## Notes ##  ",
                    "> ## Notes"):
            with self.subTest(heading=end):
                text = f"# T\n\n{GOALS}### Use cases\n{CASE}{end}\n- [ ] x < 3 & y\n"
                self.assertTrue(has_use_cases(text))
                self.assertEqual(_failures(text, text), [])
        for end in ("######", "### ", "#Notes", "####### Notes", "\\## Notes"):
            with self.subTest(not_a_goals_end=end):
                forbidden = f"# T\n\n{GOALS}### Use cases\n{CASE}{end}\n- [ ] x < 3 & y\n"
                self.assertFalse(has_use_cases(forbidden))
                self.assertEqual([f.split(" needs")[0] for f in _failures(forbidden, forbidden)],
                                 ["use_cases_missing: spec.md", "use_cases_missing: acceptance.md"])

    def test_empty_title_heading_ends_the_use_cases_block(self):
        for empty in ("### ", "###", "###### ##"):
            with self.subTest(empty=empty):
                text = f"# T\n\n{GOALS}### Use cases\n\n{empty}\n{CASE}\n## Non-goals\n- n\n"
                self.assertEqual([f.split(" needs")[0] for f in _failures(COMPLETE, text)],
                                 ["use_cases_missing: acceptance.md"])
                self.assertEqual([f.split(" needs")[0] for f in _failures(text, COMPLETE)], ["use_cases_missing: spec.md"])

    def test_a_later_goals_heading_never_reopens_the_section(self):
        again = "## Goals and acceptance criteria\n- [ ] a < b & c\n```\n"
        for second in (again, again.replace("## Goals and acceptance criteria", "Goals and acceptance criteria\n---")):
            with self.subTest(second=second):
                self.assertEqual(_failures(COMPLETE + second, COMPLETE + second), [])
        late = f"# T\n\n{GOALS}\n## Non-goals\n- n\n{GOALS}### Use cases\n{CASE}"
        self.assertEqual([f.split(" needs")[0] for f in _failures(COMPLETE, late)], ["use_cases_missing: acceptance.md"])
        self.assertEqual([f.split(" needs")[0] for f in _failures(late, COMPLETE)], ["use_cases_missing: spec.md"])

    def test_missing_markdown_it_refuses_as_unverifiable(self):
        from unittest import mock

        with mock.patch.dict(sys.modules, {"markdown_it": None}):
            with self.assertRaises(ImportError):
                has_use_cases(COMPLETE)
            failures = _failures(COMPLETE, COMPLETE)
        self.assertEqual([f.split(" cannot")[0] for f in failures],
                         ["use_cases_unverifiable: spec.md", "use_cases_unverifiable: acceptance.md"])
        self.assertTrue(all("`markdown_it`" in f and "markdown-it-py" in f and "/" not in f for f in failures), failures)
        self.assertEqual(_failures(COMPLETE, COMPLETE), [])

    def test_missing_files_keep_their_own_checks_and_investigate_has_none(self):
        state = dg.HandoffState(spec_text=None, acceptance_text=None, report_ok=True, scenario_entries=())
        self.assertEqual([f.split(":")[0] for f in dg.define_handoff_failures(_card(), state)],
                         ["spec_missing", "acceptance_missing", "scenarios_missing"])
        self.assertEqual(_failures("", "", mode="investigate"), [])


def _doc(title: str = "# T", goals: str = GOALS, heading: str = "### Use cases", body: str = CASE, tail: str = "") -> str:
    return f"{title}\n\n{goals}{heading}\n{body}\n## Non-goals\n- n\n{tail}"


NO_ACTION = "- Starting state: s. Expected: e.\n"
SPEC_ONLY_VARIANTS = (
    "- Starting state: s. action: a. Expected: e.\n", "- Starting state: before Action: a. Action: a. Expected: e.\n",
    "- Starting state: s. Action: a.\nExpected: e.\n", "- Starting state: s. Action: a. Expected: ...\n")
# Unit 1's amended use cases (d_8ec3987a585b), in order: (case, spec.md, acceptance.md, documents refused).
AMENDED_USE_CASES = (
    ("no use cases in acceptance.md", _doc(), _doc(heading="", body=""), ["acceptance.md"]),
    ("one complete entry in each file", _doc(), _doc(), []),
    ("only entry lacks the action label", _doc(body=NO_ACTION), _doc(body=NO_ACTION), ["spec.md", "acceptance.md"]),
    ("ampersand in the spec.md title", _doc(title="# Greet & wave"), _doc(), ["spec.md"]),
    ("less-than in an acceptance.md checkbox", _doc(), _doc(goals=f"{GOALS}- [ ] retries stay below < 3\n"),
     ["acceptance.md"]),
    ("fence, less-than and ampersand after Goals", _doc(tail="```\n<b> & c\n```\n"), _doc(tail="## Notes\n<i>&\n"), []),
    ("fence line inside Goals", _doc(goals=f"{GOALS}```\n- [ ] y\n```\n"), _doc(), ["spec.md"]),
    ("closing-hash headings", _doc(heading="### Use cases ###"), _doc(heading="### Use cases ###"), []),
    ("complete entry then an incomplete one", _doc(body=CASE + NO_ACTION), _doc(body=CASE + NO_ACTION), []),
    ("every entry incomplete", *[_doc(body=NO_ACTION + "- Action: a. Starting state: s. Expected: e.\n")] * 2,
     ["spec.md", "acceptance.md"]),
    *((f"spec.md entry {body!r}", _doc(body=body), _doc(), ["spec.md"]) for body in SPEC_ONLY_VARIANTS),
    ("level-two heading", _doc(heading="## Use cases"), _doc(), ["spec.md"]),
    ("heading only in Non-goals", _doc(heading="", body="", tail=f"### Use cases\n{CASE}"), _doc(), ["spec.md"]),
)


class TestAmendedUnitOneUseCases(unittest.TestCase):
    def test_each_amended_use_case(self):
        for name, spec, acceptance, refused in AMENDED_USE_CASES:
            with self.subTest(name):
                failures = _failures(spec, acceptance)
                self.assertEqual([f.split(" needs")[0] for f in failures], [f"use_cases_missing: {d}" for d in refused])
                self.assertTrue(all("no ``` or ~~~, `<` or `&`" in f and "at least one complete" in f
                                    for f in failures), failures)


class TestUseCasesThroughTheHook(unittest.TestCase):
    """`kanban_complete` of a real factory Define Card, through the worker `pre_tool_call` hook."""

    def test_kanban_complete_blocks_until_both_files_hold_use_cases(self):
        from unittest import mock

        from factonio.entrypoints import agent_tools
        from factonio.orchestrator import start_workstream
        from tests.test_workstream_modes import _register

        with contextlib.ExitStack() as stack:
            home = stack.enter_context(isolated_hermes_home(stores=True))
            stack.enter_context(mock.patch.dict(os.environ, {"HERMES_PROFILE": ""}))
            for key in ("HERMES_TENANT", "HERMES_KANBAN_TASK"):
                os.environ.pop(key, None)
            dg.clear_define_card_cache()
            stack.callback(dg.clear_define_card_cache)
            _register(home)
            hook = agent_tools.make_pre_tool_call_hook(None)
            res = start_workstream("acme/sample", "Request use cases", mode="feature", issue_number=101)
            Path(res["spec_path"]).write_text(COMPLETE + DAG)
            Path(res["acceptance_path"]).write_text(f"# A\n\n{GOALS}\n## Non-goals\n- n\n")
            Path(res["holdout_dir"]).mkdir(parents=True, exist_ok=True)
            (Path(res["holdout_dir"]) / "s1.md").write_text("Given ... When ... Then ...\n")

            def complete() -> Any:
                with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": res["task_id"]}):
                    return hook(tool_name="kanban_complete", args={"summary": "spec written"})

            out = complete()
            assert out is not None
            self.assertEqual(out["action"], "block")
            lines = out["message"].splitlines()
            self.assertIn("1 check(s) failed.", lines[0])
            self.assertTrue(lines[1].startswith("- use_cases_missing: acceptance.md "), lines[1])
            self.assertNotIn(res["acceptance_path"], out["message"])
            Path(res["acceptance_path"]).write_text(COMPLETE)
            self.assertIsNone(complete())


if __name__ == "__main__":
    unittest.main()
