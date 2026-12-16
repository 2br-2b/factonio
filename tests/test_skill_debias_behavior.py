"""Contract tests: Behavior Check gates HERMES_HOME to Hermes Repositories and checks out PRs reliably."""

from __future__ import annotations

import re
import sys
import unittest

from tests._env import PLUGIN_ROOT

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

SKILL = "skills/verify-behavior/SKILL.md"
REF = "skills/verify-behavior/references/harness-and-verdict-reference.md"

HERMES_GATE = "only when verifying Hermes Agent or a Hermes plugin"
OWN_STATE = ("temp directory", "test DB", "env vars")
FULL_CLONE = ("gh repo clone <owner/repo> app`", "cd app && gh pr checkout <pr_number>")
FALLBACK = ("git fetch origin pull/<pr_number>/head && git checkout --detach FETCH_HEAD", "git fetch --unshallow")
SUBMODULE_LFS = (".gitmodules", "git submodule update --init --recursive", "filter=lfs", "git lfs pull")
RETIRED_PROSE = re.compile(
    r"(?i:black-?box|diff check|diff verification|fix[- ]rounds?|work units?|verify panel)|"
    r"\bImplementation\b|\bDefinition\b|\b[Rr]epo(?:s|'s)?\b"
)
CODE_SPAN = re.compile(r"```.*?```|`[^`\n]*`", re.DOTALL)
FENCED_BLOCK = re.compile(r"^```.*?^```[^\n]*$", re.M | re.S)
SKILL_VIEW = re.compile(r'skill_view\(name="([^"]*)"')


def _read(rel: str) -> str:
    return (PLUGIN_ROOT / rel).read_text(encoding="utf-8")


def _section(text: str, heading: str, end: str) -> str:
    return text.split(heading, 1)[1].split(end, 1)[0]


def _checkout_step(text: str) -> str:
    return _section(text, "\n2. **Exact checkout:**", "**Local unpublished branch mode")


class TestReliableCheckout(unittest.TestCase):
    def test_no_shallow_depth_50_clone_anywhere(self):
        for rel in (SKILL, REF):
            with self.subTest(path=rel):
                self.assertNotIn("--depth 50", _read(rel))
                self.assertNotRegex(_read(rel), r"gh repo clone [^\n`]*--depth")

    def test_skill_checkout_full_clone_fallback_submodules_lfs(self):
        step = _checkout_step(_read(SKILL))
        for needle in (*FULL_CLONE, *FALLBACK, *SUBMODULE_LFS, "`git rev-parse HEAD` matches the PR's `head_sha`"):
            self.assertIn(needle, step)
        self.assertLess(step.index(FULL_CLONE[1]), step.index(FALLBACK[0]))

    def test_reference_checkout_recipe(self):
        long_form = _section(_read(REF), "## Isolated checkout (long form)", "\n## ")
        pr_mode = long_form.split("Local unpublished branch mode", 1)[0]
        for needle in ("default full clone", "gh repo clone <owner/repo> app\n", *FALLBACK, *SUBMODULE_LFS,
                       "`--filter=blob:none`", "shallow clone", "more than 50 commits behind base",
                       "`git-lfs` is unavailable", "pointer files", "`disclosed_limits`", "`inconclusive`"):
            self.assertIn(needle, pr_mode)

    def test_checkout_flow_keeps_information_barrier(self):
        for rel in (SKILL, REF):
            commands = "\n".join(FENCED_BLOCK.findall(_read(rel)))
            with self.subTest(path=rel):
                for banned in ("git diff", "git show", "git log -p", "gh pr diff"):
                    self.assertNotIn(banned, commands)
        skill = _read(SKILL)
        self.assertIn("git clone --no-hardlinks <repo_path> app && cd app && git checkout --detach <head_sha>", skill)
        self.assertIn("Verify `git rev-parse HEAD` equals the Card's `head_sha`", skill)
        self.assertIn("Never run `git diff`, `git show`, `gh pr diff`, or read source files", skill)


class TestHermesHomeGate(unittest.TestCase):
    def test_skill_gates_recipe_to_hermes_repositories(self):
        skill = _read(SKILL)
        step = _section(skill, "\n3. **Pin an isolated Hermes home", "```bash")
        for needle in (HERMES_GATE, "On other Repositories skip it", "target Repository's own", *OWN_STATE):
            self.assertIn(needle, step)
        recipe = _section(skill, "Pin an isolated Hermes home", "### 2.")
        for var in ("HERMES_HOME", "HERMES_KANBAN_DB", "HERMES_KANBAN_WORKSPACES_ROOT", "mktemp -d"):
            self.assertIn(var, recipe)
        drive = _section(skill, "**Drive from the user's point of view.**", "\n5. ")
        self.assertNotIn("isolated `HERMES_HOME`", drive)
        self.assertIn("`HERMES_HOME` on Hermes Repositories", drive)

    def test_reference_gates_recipe_to_hermes_repositories(self):
        ref = _read(REF)
        home = ref.split("Isolated Hermes home", 1)[1].split("\n\n", 1)[0]
        for needle in (HERMES_GATE, "skip the `HERMES_HOME` recipe", *OWN_STATE):
            self.assertIn(needle, home)
        drive = _section(ref, "## Driving from the user's point of view (long form)", "\n## ")
        for needle in ("**Fresh state:**", "**Common gotchas:**"):
            line = drive.split(needle, 1)[1].split("\n", 1)[0]
            self.assertIn("Hermes Agent or a Hermes plugin", line)


class TestBehaviorSkillBudgetAndGlossary(unittest.TestCase):
    def test_skill_keeps_headroom(self):
        from factonio.evals.eval_skills import measure_skill_bloat

        res = measure_skill_bloat(PLUGIN_ROOT / SKILL)
        self.assertEqual(res["status"], "ok", res)
        self.assertLessEqual(res["estimated_tokens"], 2850)
        self.assertLessEqual(res["chars"], 11400)

    def test_glossary_prose_and_no_foreign_skill_view(self):
        self.assertTrue(RETIRED_PROSE.search(CODE_SPAN.sub("", "the per-repo Blackbox pass")))
        for rel in (SKILL, REF):
            text = _read(rel)
            with self.subTest(path=rel):
                self.assertEqual(RETIRED_PROSE.findall(CODE_SPAN.sub("", text)), [])
        names = SKILL_VIEW.findall(FENCED_BLOCK.sub("", _read(SKILL)))
        self.assertTrue(names)
        self.assertEqual([n for n in names if n != "factonio:verify-behavior"], [])


if __name__ == "__main__":
    unittest.main()
