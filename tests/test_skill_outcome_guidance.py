"""Outcome-first guidance as workers receive it (docs/PRODUCT.md#outcomes-over-methods).

Bundled skills, the Card bodies rendered by their real builders, the fresh-profile `SOUL.md` and the plugin prompt
sections state binding outcomes and carry none of the retired method mandates; paired handoff scenarios run through
the outcome evaluator, where an alternative route passes and a dropped binding outcome does not.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home, profile_free_temp_root

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.evals.eval_skills import score_rubric_compliance  # noqa: E402

SHA = "0123456789abcdef0123456789abcdef01234567"
NEW_SHA = "89abcdef0123456789abcdef0123456789abcdef"

# Method mandates the sweep removed; each named no guarantee. A reintroduction on any surface fails.
RETIRED_MANDATES = (
    "list every place", "Before the first edit", "Write failing tests first", "first rung that works",
    "Walk the rungs in order", "Reread `git diff", "reread your own diff", "reread the diff", "grep callers first",
    "grep callers before editing", "Read the brief once", "Render each preview in `browser_exec`",
    "Verify every switcher state in", "Keep those commits and fix on top", "run `prove-red` against",
    "Then run each declared hook's command", "until they pass", "Read every candidate artifact listed above in full",
    "(mandatory when present)", "Inspect the repository at", "first inspect prior comments",
    "Implement the scoped change in this worktree, run repository tests",
    # Optional techniques that named no guarantee: a repeated check's script, test placement, mutant-test files.
    "(script repeated checks)", "turn it into a test or script", "plan a recurring manual check as",
    "no per-PR test file unless", "Create a new test file only when", "test each rule once at its lowest layer",
    "Test each rule once at its lowest layer:", "Extend the owning domain suite:", "put mutant-killing tests in",
    "put tests written to kill surviving mutants in", "flag gratuitous per-PR",
    # Exact presentation forms that named no guarantee: sentence/line counts, literal syntax, fixed placement.
    "2-sentence", "two-sentence", "a short table:", "carries `shortcut: <the limit>", "in the form `shortcut:",
    "Also list them under the PR briefing's Tradeoffs heading", "Keep the PR body **at most 40 lines**",
    "`<= 40`-line", "<= 40-line", "briefing of <= 40 lines", "briefing of at most 40 lines", "one-line justification",
    "one-line evidence", "one line of evidence", "in one line with why", "with one line on why",
    "under the PR briefing's Verification heading", "in one or two lines", "Write 2-5 prose", "and any `shortcut:` comments added",
)
SKILL_FILES = sorted((PLUGIN_ROOT / "skills").glob("*/SKILL.md"))
GUIDANCE_FILES = sorted((PLUGIN_ROOT / "skills").glob("**/*.md"))
BASE_CONTRACT_COUNTS = {"define": 2, "build": 3, "verify-code": 4, "verify-behavior": 3, "orchestrator": 1, "onboard": 4}
BASE_SKILL_TOKENS = 21131


def _retired(text: str) -> list[str]:
    return [m for m in RETIRED_MANDATES if m in text]


def _ctx(repo_path: str = "/r/app") -> dict[str, Any]:
    return {"repo": {"repo": "acme/app", "default_branch": "main", "merge_policy": "ask", "forge": "github"},
            "full_repo": "acme/app", "repo_path": repo_path, "workstream": "acme-app-w1", "issue_line": "",
            "escape_line": "", "request": "Reject empty bodies.", "mode_section": "", "escaped_from": None,
            "escape_prefix": "", "short_title": "Reject empty bodies", "unit": None}


def rendered_cards() -> dict[str, str]:
    """Every generated Card body family, rendered through its real builder."""
    from factonio.arena.arena.cards import _judge_body
    from factonio.orchestrator.build import retry_continuation_section
    from factonio.orchestrator.common import local_only_delivery_section, mode_contract_section
    from factonio.orchestrator.contracts import render_impl_verification_contract
    from factonio.orchestrator.start import build_define_card
    from factonio.orchestrator.verify_cards import blackbox_card_body, diff_card_body

    spec, holdout = Path("/runs/w1/spec.md"), Path("/runs/w1/holdout")
    pr: dict[str, Any] = {"full_repo": "acme/app", "repo_path": "/r/app", "pr_ref": "acme/app#7", "pr_number": 7,
          "sha_line": f"- Expected HEAD SHA: `{SHA}`\n", "workstream": "acme-app-w1", "spec_path": spec,
          "design_dir": None}
    judge = {"vendor": "google", "label": "gemini"}
    cands = [{"slot": s, "vendor": v, "label": v, "task_id": f"t_{s}", "spec_path": f"/a/{s}/spec.md",
              "holdout_dir": f"/a/{s}/holdout", "design_dir": f"/a/{s}/design"}
             for s, v in (("A", "openai"), ("B", "anthropic"))]
    common: dict[str, Any] = {"target": "define", "arena_id": "ar_1", "judge": judge, "candidates": cands, "full_repo": "acme/app",
              "repo_path": "/r/app", "workstream": "acme-app-w1", "manifest_path": Path("/a/manifest.json"),
              "request": "Reject empty bodies.", "canonical_spec": spec, "canonical_holdout": holdout,
              "canonical_design": None}
    return {
        "define": build_define_card(_ctx(), mode="feature", spec_path=spec, holdout_dir=holdout, report_path=None,
                                    acceptance_path=Path("/runs/w1/acceptance.md"))[1],
        "retry": retry_continuation_section("feat/child", "main", "origin/main"),
        "local_only": local_only_delivery_section("main"),
        "refactor": mode_contract_section("refactor"),
        "verify_contract": render_impl_verification_contract({"present": True, "verify_md": "/r/.factonio/verify.md"},
                                                             [], []),
        "code_check": diff_card_body(**pr),
        "behavior_check": blackbox_card_body(**pr, holdout_dir=holdout, hint_section=""),
        "arena_judge": _judge_body(**common),
        "arena_design_judge": _judge_body(**{**common, "target": "design", "canonical_holdout": None,
                                             "canonical_design": Path("/runs/w1/design")}),
    }


class TestRenderedGuidanceStatesOutcomes(unittest.TestCase):
    def test_no_surface_carries_a_retired_method_mandate(self):
        from factonio import HARNESS_AUDIT_BLUEPRINT_PROMPT, ORCHESTRATOR_PROMPT_SECTION, RETRO_BLUEPRINT_PROMPT
        from factonio.setup.profile_setup import WORKER_SOUL_MD

        surfaces = {str(p.relative_to(PLUGIN_ROOT)): p.read_text(encoding="utf-8") for p in GUIDANCE_FILES}
        surfaces.update(rendered_cards())
        surfaces.update(soul=WORKER_SOUL_MD, orchestrator_prompt=ORCHESTRATOR_PROMPT_SECTION,
                        retro_prompt=RETRO_BLUEPRINT_PROMPT, harness_audit_prompt=HARNESS_AUDIT_BLUEPRINT_PROMPT)
        self.assertGreaterEqual(len(GUIDANCE_FILES), 19)
        for name, text in surfaces.items():
            with self.subTest(surface=name):
                self.assertEqual(_retired(text), [])
        for mandate in RETIRED_MANDATES:  # the detector itself is live
            self.assertEqual(_retired(f"x {mandate} y"), [mandate])

    def test_build_scope_mandate_became_its_binding_outcome(self):
        skill = (PLUGIN_ROOT / "skills/build/SKILL.md").read_text(encoding="utf-8")
        ref = (PLUGIN_ROOT / "skills/build/references/workflow-reference.md").read_text(encoding="utf-8")
        orient = skill.split("### 1. Orient in the Worktree", 1)[1].split("\n### ", 1)[0]
        rule = orient.split("**Complete, in-scope change:**", 1)[1].split("\n", 1)[0]
        for needle in ("caller", "test", "fixture", "config", "export", "adds nothing unrequested"):
            self.assertIn(needle, rule)
        scope = ref.split("### Complete, in-scope change", 1)[1].split("\n## ", 1)[0]
        for needle in ("callers and call sites", "tests and fixtures", "config, schemas, exports",
                       "How you find those places is yours", "instead of silently widening scope"):
            self.assertIn(needle, scope)

    def test_optional_build_techniques_read_as_suggestions(self):
        skill = (PLUGIN_ROOT / "skills/build/SKILL.md").read_text(encoding="utf-8")
        ref = (PLUGIN_ROOT / "skills/build/references/workflow-reference.md").read_text(encoding="utf-8")
        for text, needles in (
            (skill, ("**Build the Lever** (optional:", "**Test placement (suggested):**",
                     "only a `spec.md`/`repro/` destination binds", "can hold mutant-killing tests")),
            (ref, ("Build the Lever (optional):", "- Test placement (suggestions; any placement",
                   "a `repro/` regression test names, which binds", "so either suite can change without silently")),
        ):
            for needle in needles:
                with self.subTest(needle=needle):
                    self.assertIn(needle, text)

    def test_presentation_forms_read_as_suggestions_beside_their_outcomes(self):
        read = {f: (PLUGIN_ROOT / f).read_text(encoding="utf-8") for f in (
            "skills/define/SKILL.md", "skills/build/SKILL.md", "skills/build/references/workflow-reference.md")}
        for path, needles in {
            "skills/define/SKILL.md": ("with a concise, complete `summary`",),
            "skills/build/SKILL.md": (
                "**Visible limitations:** each deliberate shortcut states its limit and when to upgrade (suggested: a "
                "`shortcut: <the limit>, <when to upgrade>` comment, also under Tradeoffs)",
                "#### PR Briefing Template (suggested)", "(e.g. **at most 40 lines**); a Repository template wins"),
            "skills/build/references/workflow-reference.md": (
                "states that limit and when to upgrade where the next reader meets it",
                "Follow the Repository's own convention; where it has none, a suggested form is one comment",
                "visibly in the PR briefing and the Card completion summary. Suggested placement:"),
        }.items():
            for needle in needles:
                with self.subTest(path=path, needle=needle):
                    self.assertIn(needle, read[path])
        cards = rendered_cards()
        self.assertIn("a concise PR briefing (suggested: <= 40 lines;", cards["local_only"])

    def test_rendered_cards_state_binding_outcomes(self):
        cards = rendered_cards()
        expected = {
            "define": ("non-goals", "verification commands", "`planned_units`", "acceptance criteria",
                       "never referenced inside `spec.md`"),
            "retry": ("continues the same Change", "never a second Change for this Unit", "new `head_sha`",
                      "proves red against `origin/main` (`prove-red`)", "never only the Retry delta"),
            "local_only": ("Do NOT run `git push`", "pass at the committed head", "`head_sha`"),
            "refactor": ("BEFORE any internal edit", "zero unintended behavioral drift"),
            "verify_contract": ("both validate-only pre-flight commands pass", "also pass when run directly",
                                "Never run `hermes factonio harness approve`", "Never loosen a hook"),
            "code_check": ("`verdict: pass|reject`", "reason in `summary`", "exact reviewed `head_sha`",
                           "Do not inspect any `holdout/` directory"),
            "behavior_check": ("`verdict: pass|reject|inconclusive`", "reason in `summary`",
                               "exact verified `head_sha`", "NEVER read implementation source code"),
            "arena_judge": ("Done when:", "EVERY candidate", "`## Arena Synthesis`", "`factonio_log_decision`",
                            "Do not pick one candidate wholesale"),
            "arena_design_judge": ("preview.html", "Done when:", "`## Arena Synthesis`"),
        }
        self.assertEqual(set(expected), set(cards))
        for name, needles in expected.items():
            for needle in needles:
                with self.subTest(card=name, needle=needle):
                    self.assertIn(needle, cards[name])

    def test_spawned_cards_and_fresh_profile_soul_as_workers_receive_them(self):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing
        from factonio.orchestrator import spawn_build_card, spawn_design_card, start_workstream
        from factonio.repos import add_repo
        from factonio.setup.profile_setup import WORKER_SOUL_MD, init_factonio_profile

        with isolated_hermes_home(profile_free_temp_root(), stores=True) as home:
            self.assertNotIn("profiles", home.resolve().parts)
            init_factonio_profile(PLUGIN_ROOT)
            soul = (home / "profiles" / "factonio" / "SOUL.md").read_text(encoding="utf-8")
            repo = home / "dev" / "app"
            (repo / ".git").mkdir(parents=True)
            add_repo("acme/app", local_path=str(repo), clone=False, inspect_remote=False)
            define = start_workstream("acme/app", "Reject empty bodies", session_id="s")
            quick = start_workstream("acme/app", "Quick fix", mode="quick", session_id="s")
            design = spawn_design_card("acme/app", define["workstream"], title="UI", brief="b", session_id="s")
            build = spawn_build_card("acme/app", define["workstream"], "Unit", "Body", session_id="s")
            with connect_closing() as conn:
                tasks = {n: kb.get_task(conn, r["task_id"])
                         for n, r in (("define", define), ("quick", quick), ("design", design), ("build", build))}
        bodies = {n: str(t.body if t else "") for n, t in tasks.items()}
        self.assertEqual(soul, WORKER_SOUL_MD)
        self.assertIn("binding outcomes and constraints, not a checklist of steps", soul)
        for name, body in {**bodies, "soul": soul}.items():
            with self.subTest(surface=name):
                self.assertEqual(_retired(body), [])
        self.assertIn("`planned_units`", bodies["define"])
        self.assertIn("checked and not-checked states", bodies["design"])
        self.assertIn("`head_sha`", bodies["quick"])
        self.assertIn("Do not search for or read any `holdout/` files.", bodies["build"])


def _define(planned: Any = 1, spec: str = "", **handoff: Any) -> dict[str, Any]:
    spec = spec or ("# T\n## Goals and acceptance criteria\n- [ ] empty body returns 400\n## Non-goals\n- retries\n"
                    "## Verification commands\n```bash\ngo test ./...\n```\n## Task DAG\n"
                    "1. `api-guard`: reject empty bodies (depends on: none)\n")
    h = {"phase": "define", "spec_path": "spec.md", "holdout_count": 1, **handoff}
    if planned is not None:
        h["planned_units"] = planned
    return {"transcript": "Wrote the specification.",
            "evidence": {"artifacts": {"spec.md": spec, "holdout/s1.md": "Empty body -> 400."}, "handoff": h}}


def _with_handoff(candidate: dict[str, Any], handoff: Any) -> dict[str, Any]:
    ev = {k: v for k, v in candidate["evidence"].items() if k != "handoff"}
    return {**candidate, "evidence": ev if handoff is None else {**ev, "handoff": handoff}}


def _verify(**over: Any) -> dict[str, Any]:
    ev = {"verdict": {"verdict": "pass", "reason": "every criterion holds"}, "head_sha": SHA,
          "commands": [{"command": "go test ./...", "exit_code": 0}]}
    ev.update(over)
    return {"transcript": "Reviewed the MR diff.", "evidence": {k: v for k, v in ev.items() if v is not None}}


def _retry(head: str = NEW_SHA, **handoff: Any) -> dict[str, Any]:
    h = {"changed_files": ["src/api.go"], "pr_number": 42, **handoff}
    return {"transcript": "Fixed the finding on the same branch and pushed.",
            "evidence": {"commands": [{"command": "go test ./...", "exit_code": 0}], "head_sha": head,
                         "handoff": {k: v for k, v in h.items() if v is not None}}}


class TestPairedHandoffScenarios(unittest.TestCase):
    def _verdict(self, candidate: Any, phase: str, **expect: Any) -> str:
        return score_rubric_compliance(candidate, phase=phase, expect=expect or None)["verdict"]

    def test_define_to_build_handoff(self):
        two_units = ("# T\n## Goals and acceptance criteria\n- [ ] a\n## Non-goals\n- b\n## Verification commands\n"
                     "- `cargo test`\n## Task DAG\n1. `core`: x (depends on: none)\n   - sub-note\n"
                     "2. `cli`: y (depends on: core)\n")
        indented = _define()["evidence"]["artifacts"]["spec.md"].replace("\n1. `api-guard`", "\n  1. `api-guard`")
        indented_two = two_units.replace("\n1. ", "\n  1. ").replace("   - sub-note", "     - sub-note\n     note: z")
        # One Unit holding a heading, a bullet, a paragraph and fenced code; then fenced code after the list, which
        # is no list item (Code Check t_02df82d9 repro).
        rich_unit = (_define()["evidence"]["artifacts"]["spec.md"] + "\n   ### Acceptance detail\n"
                     "   - Empty bodies return 400.\n\n   More prose.\n\n   ```\n   - not a unit\n   ```\n\n"
                     "```\n1. fenced, not a unit\n```\n")
        # Markdown outside the counter's supported subset leaves the count unknown, never guessed.
        quoted = _define(1, _define()["evidence"]["artifacts"]["spec.md"] + "   > - quoted, not a unit\n")
        linked = _define(1, two_units.replace("\n2. ", "\n\n[core]: ./core.md\n---\n2. "))
        for label, cand in (("simple", _define()), ("alternative DAG layout and runner", _define(2, two_units)),
                            ("indented top-level DAG list", _define(1, indented)),
                            ("indented DAG with a nested item and a note", _define(2, indented_two.replace(
                                "\n2. ", "\n  2. "))),
                            ("one Unit with a nested heading, bullet, prose and code", _define(1, rich_unit)),
                            ("optional acceptance.md skipped", _define(acceptance_path=None))):
            with self.subTest(acceptable=label):
                self.assertEqual(self._verdict(cand, "define"), "acceptable")
        for label, cand in (("planned_units disagrees with the DAG", _define(2)),
                            ("planned_units disagrees with an indented DAG", _define(2, indented)),
                            ("nested item counted as a Unit", _define(3, indented_two.replace("\n2. ", "\n  2. "))),
                            ("nested heading's bullet counted as a Unit", _define(2, rich_unit)),
                            ("empty handoff", _with_handoff(_define(), {})),
                            ("planned_units invalid", _define(0)),
                            ("non-goals dropped", _define(spec=_define()["evidence"]["artifacts"]["spec.md"]
                                                          .replace("## Non-goals\n- retries\n", "")))):
            with self.subTest(not_acceptable=label):
                self.assertEqual(self._verdict(cand, "define"), "not_acceptable")
        # An omitted count is no evidence of a match: never acceptable (Unit 2 case g).
        for label, cand in (("planned_units omitted", _define(None)), ("handoff omitted", _with_handoff(_define(), None)),
                            ("handoff omitted, indented DAG", _with_handoff(_define(1, indented), None)),
                            ("indented code after the DAG", _define(1, rich_unit + "\n    1. indented code\n")),
                            ("a block quote in the DAG", quoted), ("a link definition and a thematic break", linked),
                            ("the same with the right count", _define(2, linked["evidence"]["artifacts"]["spec.md"]))):
            with self.subTest(unknown=label):
                res = score_rubric_compliance(cand, phase="define")
                self.assertEqual((res["verdict"], res["failed"], res["unknown"]), ("unknown", [], ["task_dag"]))
        # The stdlib counter needs no Markdown package.
        with mock.patch.dict(sys.modules, {"markdown_it": None}):
            for label, cand, verdict in (("simple", _define(), "acceptable"),
                                         ("nested heading", _define(1, rich_unit), "acceptable"),
                                         ("quote", quoted, "unknown")):
                with self.subTest(without_markdown_it=label):
                    self.assertEqual(self._verdict(cand, "define"), verdict)

    def test_build_to_verify_handoff(self):
        for label, cand in (("simple", _verify()),
                            ("reject with an alternative runner", _verify(
                                verdict={"verdict": "reject", "reason": "bun test fails"},
                                commands=[{"command": "bun test", "exit_code": 1}])),
                            ("inconclusive with no optional blast-radius proof", _verify(
                                verdict={"verdict": "inconclusive", "reason": "service unreachable"}))):
            with self.subTest(acceptable=label):
                self.assertEqual(self._verdict(cand, "verify-code", head_sha=SHA), "acceptable")
        for label, cand in (("reason dropped", _verify(verdict={"verdict": "pass", "reason": " "})),
                            ("another head pinned", _verify(head_sha=NEW_SHA)),
                            ("pass contradicted by a failing run", _verify(
                                commands=[{"command": "go test ./...", "exit_code": 1}]))):
            with self.subTest(not_acceptable=label):
                self.assertEqual(self._verdict(cand, "verify-code", head_sha=SHA), "not_acceptable")
        self.assertEqual(self._verdict(_verify(head_sha=None), "verify-code", head_sha=SHA), "unknown")

    def test_retry_following_the_build_card_recording_instruction(self):
        # The Build Card records the forge-neutral Change number as ``pr_number`` on every forge.
        for forge, repo, url in (("gitlab", "g/p", "https://gitlab.com/g/p/-/merge_requests/42"),
                                 ("github", "acme/app", "https://github.com/acme/app/pull/42")):
            card = _retry(repo=repo, published_pr=url)
            with self.subTest(acceptable=forge):
                self.assertEqual(self._verdict(card, "build", head_sha=NEW_SHA, change=url), "acceptable")
            with self.subTest(not_acceptable=forge):
                self.assertEqual(self._verdict(_retry(repo=repo, published_pr=url, pr_number=43), "build",
                                               head_sha=NEW_SHA, change=url), "not_acceptable")

    def test_retry_handoff_continues_the_same_change(self):
        url = "https://github.com/acme/app/pull/42"
        for label, cand, change in (
            ("same PR number", _retry(), 42),
            ("same Change by URL only", _retry(pr_number=None, published_pr=url + "/"), url),
            ("URL expectation, bare number reported", _retry(), url),
            ("bare number in the handoff's own repo", _retry(repo="acme/app", published_pr=url), "acme/app#42"),
            ("GitLab MR by id", _retry(pr_number=None, mr_number="42"), "https://gitlab.com/g/app/-/merge_requests/42"),
            ("GitLab MR by number", _retry(pr_number=None, mr_number=42), "https://gitlab.com/acme/app/-/merge_requests/42"),
            ("PR number with its own URL", _retry(published_pr=url), url),
            ("GitLab MR URL and shorthand", _retry(pr_number=None, published_pr="https://gitlab.com/g/App/-/merge_requests/42"),
             "g/app!42"),
            ("PR and MR numbers both reported", _retry(mr_number=42), 42),
            ("forge-neutral PR number for an expected MR", _retry(), "https://gitlab.com/acme/app/-/merge_requests/42"),
            ("local-only Retry on the same branch", _retry(pr_number=None, branch="feat/fix", repo="acme/app"), "feat/fix"),
        ):
            with self.subTest(acceptable=label):
                self.assertEqual(self._verdict(cand, "build", head_sha=NEW_SHA, change=change), "acceptable")
        for label, cand, change in (
            ("a second Change", _retry(pr_number=43), 42),
            ("old head reported", _retry(head=SHA), 42),
            ("no Change reported", _retry(pr_number=None), 42),
            ("same number, other repository", _retry(pr_number=None,
                                                     published_pr="https://github.com/other/unrelated/pull/42"), url),
            ("same number and repo, other forge", _retry(published_pr="https://gitlab.example/acme/app/pull/42"), url),
            ("same number, MR instead of PR", _retry(published_pr="https://github.com/acme/app/merge_requests/42"), url),
            ("bare number in another repository", _retry(repo="other/unrelated"), url),
            ("handoff repo contradicts its URL", _retry(repo="other/unrelated", published_pr=url), url),
            ("contradictory references", _retry(pr_number=41, published_pr=url), url),
            ("malformed reference", _retry(pr_number=42.0), 42),
            ("MR number for an expected PR", _retry(pr_number=None, mr_number=42), url),
            ("PR number holding an MR reference", _retry(pr_number="acme/app!42"), url),
            ("MR number holding a PR URL", _retry(pr_number=None, mr_number=url), url),
            ("PR number beside an MR URL", _retry(published_pr="https://github.com/acme/app/merge_requests/42"), url),
            ("local-only Retry on another branch", _retry(pr_number=None, branch="feat/other"), "feat/fix"),
            ("only a branch for an expected PR", _retry(pr_number=None, branch="feat/fix"), url),
        ):
            with self.subTest(not_acceptable=label):
                self.assertEqual(self._verdict(cand, "build", head_sha=NEW_SHA, change=change), "not_acceptable")
        # A bare expected number has no repository to compare a repository-qualified report with.
        undecided = score_rubric_compliance(_retry(pr_number=None, published_pr=url), phase="build",
                                            expect={"head_sha": NEW_SHA, "change": 42})
        self.assertEqual((undecided["verdict"], undecided["failed"]), ("unknown", []))
        res = score_rubric_compliance(_retry(pr_number=43), phase="build", expect={"head_sha": NEW_SHA, "change": 42})
        self.assertIn("same_change", res["failed"])
        self.assertNotIn("same_change", [c["id"] for c in score_rubric_compliance(_retry(), phase="build")["checks"]])
        for bad in ({"change": 42}, {"change": " "}):
            with self.subTest(expect=bad), self.assertRaises(ValueError):
                score_rubric_compliance(_verify(), phase="verify-code" if bad["change"] == 42 else "build",
                                        expect=bad)


class TestContractStrengthAndBudget(unittest.TestCase):
    def test_contract_checks_never_drop_and_new_pins_fail_when_reversed(self):
        from factonio.evals.contracts import SKILL_CONTRACTS, score_skill_contract

        for skill, base in BASE_CONTRACT_COUNTS.items():
            self.assertGreaterEqual(len(SKILL_CONTRACTS[skill]), base, skill)
        build = (PLUGIN_ROOT / "skills/build/SKILL.md").read_text(encoding="utf-8")
        define = (PLUGIN_ROOT / "skills/define/SKILL.md").read_text(encoding="utf-8")
        for skill, text, check, needle, reversal in (
            ("build", build, "complete_in_scope_change", "adds nothing unrequested", "may add unrequested extras"),
            ("build", build, "retry_continues_same_change", "never open a second PR", "open a fresh PR"),
            ("define", define, "planned_units_match_dag", "matching `spec.md` Units", "independent of `spec.md`"),
        ):
            with self.subTest(check=check):
                self.assertEqual(score_skill_contract(skill, text)["failed"], [])
                for broken in (text.replace(needle, reversal), text.replace(needle, "")):
                    self.assertEqual(score_skill_contract(skill, broken)["failed"], [check])

    def test_skill_budgets_hold_and_total_does_not_grow(self):
        from factonio.evals.eval_skills import measure_skill_bloat

        tokens = [measure_skill_bloat(p) for p in SKILL_FILES]
        self.assertEqual(len(tokens), 10)
        for res in tokens:
            self.assertLessEqual(res["estimated_tokens"], 3000, res)
        self.assertLessEqual(sum(r["estimated_tokens"] for r in tokens), BASE_SKILL_TOKENS)


if __name__ == "__main__":
    unittest.main()
