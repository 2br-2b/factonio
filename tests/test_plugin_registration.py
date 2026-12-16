"""Clean-room tests for Factonio plugin manifest, registration, and skill loading."""

from __future__ import annotations

import json
import os
import re
import sys
import unittest
from typing import Any
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home

# Allow importing the plugin package by name `factonio` during unit tests.
if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

TOPIC_GUIDES = ("docs/pipeline.md", "docs/configuration.md", "docs/cli-and-tools.md", "docs/compatibility.md")


def readme_and_guides() -> str:
    """README plus every topic guide it links, each linking back, so no orphan file can carry a documented contract."""
    readme = (PLUGIN_ROOT / "README.md").read_text(encoding="utf-8")
    parts = [readme]
    for rel in TOPIC_GUIDES:
        if f"]({rel})" not in readme:
            raise AssertionError(f"README.md must link {rel}")
        guide = (PLUGIN_ROOT / rel).read_text(encoding="utf-8")
        if "](../README.md)" not in guide:
            raise AssertionError(f"{rel} must link back to ../README.md")
        parts.append(guide)
    return "\n\n".join(parts)


class TestPluginRegistration(unittest.TestCase):
    def test_hermes_plugin_manager_loads_factonio_cleanly(self):
        from hermes_cli.plugins import PluginManager
        from hermes_cli.plugins_manifest import parse_manifest_file

        with isolated_hermes_home() as home:
            plugin_link = home / "plugins" / "factonio"
            plugin_link.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(str(PLUGIN_ROOT), str(plugin_link))

            # Write minimal vanilla config enabling factonio
            (home / "config.yaml").write_text(
                "plugins:\n  enabled:\n    - factonio\n",
                encoding="utf-8",
            )

            manifest = parse_manifest_file(plugin_link / "plugin.yaml", plugin_link, "user", "")
            self.assertIsNotNone(manifest)
            assert manifest is not None
            self.assertEqual(manifest.name, "factonio")

            mgr = PluginManager()
            mgr.discover_and_load(force=True)

            # 1. All 6 phase auxiliary tasks registered
            aux_keys = set(mgr._aux_tasks.keys())
            self.assertTrue(
                {"factonio_define", "factonio_design", "factonio_build", "factonio_verify", "factonio_watchdog",
                 "factonio_summary"}
                <= aux_keys,
                f"Missing aux tasks: {aux_keys}",
            )

            # 2. All 9 bundled skills resolvable as `factonio:<name>`
            expected_skills = {
                "factonio:orchestrator",
                "factonio:define",
                "factonio:design",
                "factonio:build",
                "factonio:verify-code",
                "factonio:verify-behavior",
                "factonio:verify-formal",
                "factonio:verify-specialist",
                "factonio:onboard",
            }
            factonio_skills = {name for name in mgr._plugin_skills if name.startswith("factonio:")}
            self.assertEqual(factonio_skills, expected_skills)
            for retired in ("factonio:implement", "factonio:verify-diff", "factonio:verify-blackbox"):
                self.assertNotIn(retired, mgr._plugin_skills)
                self.assertIsNone(mgr.find_plugin_skill(retired))
            for qname in expected_skills:
                p = mgr.find_plugin_skill(qname)
                self.assertIsNotNone(p, f"Could not resolve {qname}")
                assert p is not None
                self.assertTrue(p.is_file())

            # 2b. Agent tools declared in plugin.yaml, including factonio_update_repo
            self.assertIn("factonio_update_repo", manifest.provides_tools)
            plugin_yaml = (PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8")
            self.assertIn("- factonio_update_repo", plugin_yaml)

            # 3. Slim system prompt section (<3,000 chars), suppressed for workers
            section = mgr._system_prompt_sections.get("factonio-routing")
            self.assertIsNotNone(section)
            assert section is not None
            rendered = section.content({}) if callable(section.content) else section.content
            self.assertTrue(100 < len(rendered) < 3000)
            self.assertIn("factonio_update_repo", rendered)
            self.assertIn("hermes factonio update", rendered)

            os.environ["HERMES_KANBAN_TASK"] = "t_worker123"
            worker_rendered = section.content({}) if callable(section.content) else section.content
            self.assertEqual(worker_rendered, "")
            os.environ.pop("HERMES_KANBAN_TASK", None)

            # 4. CLI subcommand, dispatch tick hook, and retro blueprint registered
            self.assertIn("factonio", mgr._cli_commands)
            self.assertTrue(any(cb for cb in mgr._hooks.get("on_kanban_dispatch_tick", [])))
            # plugin.yaml provides_hooks is in exact parity with the hooks the plugin registers.
            registered = {name for name, cbs in mgr._hooks.items() if any(
                "summary_hooks" in getattr(cb, "__module__", "") or "factonio" in getattr(cb, "__module__", "")
                for cb in cbs)}
            self.assertEqual(registered, set(manifest.provides_hooks))
            self.assertEqual(set(manifest.provides_hooks), {"on_kanban_dispatch_tick", "kanban_task_blocked",
                                                            "kanban_task_completed", "on_kanban_worker_exited",
                                                            "pre_tool_call", "post_approval_response"})
            # 4b. The merge/publish policy gate is live: other tools pass, an unapproved `ask` merge is vetoed.
            self.assertEqual(mgr.invoke_hook("pre_tool_call", tool_name="terminal", args={}), [])
            vetoes = mgr.invoke_hook("pre_tool_call", tool_name="factonio_land_change", args={"repo": "acme/x"})
            self.assertEqual([v["action"] for v in vetoes], ["block"])
            # 4c. Worker `kanban_complete` summaries stay barrier-clean; non-workers and clean summaries pass.
            leak, clean = {"summary": "holdout/s1.md passed"}, {"summary": "4 hidden verification scenarios passed"}
            self.assertEqual(mgr.invoke_hook("pre_tool_call", tool_name="kanban_complete", args=leak), [])
            with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_worker123"}):
                vetoes = mgr.invoke_hook("pre_tool_call", tool_name="kanban_complete", args=leak)
                self.assertEqual([v["action"] for v in vetoes], ["block"])
                self.assertIn("[redacted]", vetoes[0]["message"])
                self.assertEqual(mgr.invoke_hook("pre_tool_call", tool_name="kanban_complete", args=clean), [])
            self.assertEqual(mgr.invoke_hook("post_approval_response", pattern_key="plugin_rule:x", choice="once"), [])
            self.assertIn("factonio:retro", mgr._automation_blueprints)
            self.assertIn("factonio:harness-audit", mgr._automation_blueprints)

            # 5. Contributor-only project skills (.agents/skills/) stay out of runtime plugin skills
            self.assertNotIn("factonio:update-readme-media", mgr._plugin_skills)

    def test_worker_sessions_register_only_the_read_and_log_tools(self):
        from factonio.entrypoints.agent_tools import TOOL_SPECS, WORKER_SAFE_TOOLS, register_tools

        class Ctx:
            def __init__(self, profile: str = "") -> None:
                self.profile_name, self.tools = profile, {}

            def register_tool(self, **kw: object) -> None:
                self.tools[kw["name"]] = kw

        self.assertEqual(WORKER_SAFE_TOOLS, frozenset({"factonio_change_gate", "factonio_log_decision", "factonio_request_intervention"}))
        with isolated_hermes_home():
            owner = Ctx()
            register_tools(owner)
            self.assertEqual(sorted(owner.tools), sorted(spec.name for spec in TOOL_SPECS))
            self.assertEqual(len(owner.tools), 19)
            for label, ctx, env in (("profile", Ctx("factonio"), {}), ("kanban run", Ctx(), {"HERMES_KANBAN_TASK": "t_w"})):
                with self.subTest(label), mock.patch.dict(os.environ, env):
                    register_tools(ctx)
                    self.assertEqual(set(ctx.tools), set(WORKER_SAFE_TOOLS))
            worker = Ctx("factonio")
            register_tools(worker)
            hidden = {k: os.environ.pop(k, None) for k in ("HERMES_PROFILE", "HERMES_KANBAN_TASK", "HERMES_TENANT")}
            try:
                out = json.loads(worker.tools["factonio_log_decision"]["handler"]({"decision": "note", "why": "w"}))
            finally:
                os.environ.update({k: v for k, v in hidden.items() if v is not None})
            self.assertEqual(out["decision"]["actor"], "worker", out)

    def test_eval_portability_cli_matches_the_standalone_tool(self):
        import argparse
        import contextlib
        import io
        import subprocess
        import tempfile

        from factonio.entrypoints.commands import register_cli

        class Ctx:
            def __init__(self) -> None:
                self.cli: dict[str, Any] = {}

            def register_cli_command(self, name: str, **kw: Any) -> None:
                self.cli[name] = kw

        def hermes(*argv: str) -> tuple[int, str]:
            ctx = Ctx()
            register_cli(ctx, PLUGIN_ROOT)
            parser = argparse.ArgumentParser(prog="hermes factonio")
            ctx.cli["factonio"]["setup_fn"](parser)
            out, code = io.StringIO(), 0
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                try:
                    ctx.cli["factonio"]["handler_fn"](parser.parse_args(list(argv)))
                except SystemExit as exc:
                    code = int(exc.code or 0)
            return code, out.getvalue()

        def standalone(*argv: str) -> tuple[int, str]:
            proc = subprocess.run([sys.executable, "-S", str(PLUGIN_ROOT / "tools" / "eval_skills.py"), *argv],
                                  cwd=PLUGIN_ROOT, capture_output=True, text=True, timeout=120)
            return proc.returncode, proc.stdout

        with isolated_hermes_home(), tempfile.TemporaryDirectory() as tmp:
            bad = os.path.join(tmp, "bad.md")
            with open(bad, "w", encoding="utf-8") as fh:
                fh.write("Run `gh pr checks 1` then pytest -q.\n")
            for argv, code in (((str(PLUGIN_ROOT / "skills"), "--json"), 0), ((bad, "--json"), 1), ((bad,), 1)):
                with self.subTest(argv=argv):
                    self.assertEqual(hermes("eval", "portability", *argv), standalone("portability", *argv))
                    self.assertEqual(hermes("eval", "portability", *argv)[0], code)
            found = json.loads(standalone("portability", bad, "--json")[1])["findings"]
        self.assertEqual([(f["rule"], f["line"]) for f in found], [("github_only", 1), ("python_only", 1)])
        self.assertIn("portability: forge/language wording", " ".join(hermes("eval", "--help")[1].split()))

    def test_contributor_project_skill_discoverable_and_not_quarantined(self):
        from agent.skill_utils import is_quarantined_project_skill, iter_skill_index_files

        skill_dir = PLUGIN_ROOT / ".agents" / "skills"
        if not skill_dir.is_dir():
            return
        discovered = {p.parent.name: p for p in iter_skill_index_files(skill_dir, "SKILL.md")}
        with isolated_hermes_home():
            for name, skill_md in discovered.items():
                self.assertFalse(
                    is_quarantined_project_skill(skill_md),
                    f"Contributor skill .agents/skills/{name}/SKILL.md was quarantined by Hermes scanner",
                )


class TestManifestGlossaryLabels(unittest.TestCase):
    """`plugin.yaml` user-facing copy uses GLOSSARY.md terms; keys, types, defaults and choices are frozen."""

    FROZEN_SCHEMA = {
        "repos_root": {"type": "str", "default": "~/dev"},
        "max_concurrent_workers": {"type": "int", "default": 4},
        "default_merge_policy": {"type": "str", "choices": ["auto", "ask"], "default": "ask"},
        "default_merge_method": {"type": "str", "choices": ["squash", "merge", "rebase"], "default": "squash"},
        "default_publish_policy": {"type": "str", "choices": ["auto", "ask"], "default": "ask"},
        "default_max_retries": {"type": "int", "default": 3},
        "design_provider": {"type": "str", "choices": ["hermes", "claude-design", "off"], "default": "hermes"},
        "design_approval": {"type": "str", "choices": ["ask", "auto"], "default": "ask"},
        "watchdog_interval_minutes": {"type": "int", "default": 5}, "stale_heartbeat_minutes": {"type": "int", "default": 20},
        "initial_progress_minutes": {"type": "int", "default": 10},
        "blocked_reminder_minutes": {"type": "int", "default": 45},
        "default_rigor": {"type": "str", "choices": ["standard", "high"], "default": "standard"},
        "default_gate_verify_on_ci": {"type": "str", "choices": ["auto", "always", "never"], "default": "auto"},
        "default_overlap_rebase_policy": {"type": "str", "choices": ["strict", "conflicts_only"], "default": "strict"},
        "verify_panel": {"type": "list", "default": []},
        "otlp_export": {"type": "str", "choices": ["off", "file", "http", "both"], "default": "off"}, "otlp_endpoint": {"type": "str", "default": ""}, "otlp_file_path": {"type": "str", "default": ""},
        "repos": {"type": "dict", "default": {}},
    }
    # Retired internal / non-glossary phrasing that must not reappear in user-facing copy.
    RETIRED = ("Implementation", "Definition", "Diff Check", "Black-Box", "Phase 1b", "Phase 3a", "Phase 3b",
               "Deterministic Gate", "Automated Checks", "Layer A", "Layer B",
               "fix rounds", "review/QA", "verification checks", "verify panel")

    def _manifest(self) -> dict:
        try:
            import hermes_yaml as yaml
        except ImportError:
            import yaml

        return yaml.safe_load((PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8"))

    def test_config_keys_types_defaults_and_choices_unchanged(self):
        schema = self._manifest()["config_schema"]
        self.assertEqual(list(schema), list(self.FROZEN_SCHEMA))
        for key, frozen in self.FROZEN_SCHEMA.items():
            entry = schema[key]
            self.assertEqual({k: v for k, v in entry.items() if k not in ("label", "description")}, frozen, key)
            self.assertIsInstance(entry.get("label"), str, key)
            self.assertIsInstance(entry.get("description"), str, key)
        raw = (PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8")
        self.assertIn('choices: [hermes, claude-design, "off"]', raw)

    def test_tools_hooks_and_identity_unchanged(self):
        manifest = self._manifest()
        self.assertEqual(manifest["provides_hooks"], ["on_kanban_dispatch_tick", "kanban_task_blocked",
                                                      "kanban_task_completed", "on_kanban_worker_exited",
                                                      "pre_tool_call", "post_approval_response"])
        self.assertEqual(len(manifest["provides_tools"]), 19)
        self.assertEqual(len(set(manifest["provides_tools"])), 19)
        for tool in ("factonio_start", "factonio_spawn_build", "factonio_spawn_verify", "factonio_land_change",
                     "factonio_publish_change", "factonio_evaluate_panel", "factonio_triage_issues"):
            self.assertIn(tool, manifest["provides_tools"])
        # An owner countersign has no agent path: only `hermes factonio countersign` and `POST /countersign`.
        self.assertEqual([t for t in manifest["provides_tools"] if "countersign" in t], [])
        self.assertEqual((manifest["name"], manifest["label"]), ("factonio", "Factonio"))

    def test_user_facing_copy_uses_glossary_terms(self):
        manifest = self._manifest()
        schema = manifest["config_schema"]
        description = " ".join(manifest["description"].split())
        for term in ("Define", "Build", "Verify", "Code Check", "Behavior Check", "Repository"):
            self.assertIn(term, description)
        self.assertEqual(schema["default_max_retries"]["label"], "Default max retries")
        labels = {"default_merge_policy": "Default merge policy", "default_merge_method": "Default merge method",
                  "default_publish_policy": "Default publish policy", "design_approval": "Design approval",
                  "default_rigor": "Default rigor", "default_gate_verify_on_ci": "Default CI pre-gate",
                  "default_overlap_rebase_policy": "Default overlap-rebase policy"}
        self.assertEqual({k: schema[k]["label"] for k in labels}, labels)
        self.assertIn("Merge Gate", schema["default_merge_policy"]["description"])
        self.assertIn("Repository", schema["default_merge_method"]["description"])
        for key in ("default_merge_policy", "default_rigor"):
            self.assertIn("Code Check", schema[key]["description"])
            self.assertIn("Behavior Check", schema[key]["description"])
        self.assertIn("Verification Panel", schema["default_rigor"]["description"])
        self.assertIn("Verification Panel", schema["verify_panel"]["label"])
        self.assertIn("Retries", schema["default_max_retries"]["description"])
        self.assertIn("Build", schema["default_publish_policy"]["description"])
        self.assertIn("Repositories", schema["repos"]["label"])
        texts = [description] + [str(e[f]) for e in schema.values() for f in ("label", "description")]
        for retired in self.RETIRED:
            for text in texts:
                self.assertNotIn(retired, text, f"retired phrase {retired!r} in {text!r}")


class TestBundledSkillRigorAndAttribution(unittest.TestCase):
    """Static contract checks on bundled phase skills, README credits, and third-party notices."""

    @staticmethod
    def _read(rel: str) -> str:
        return (PLUGIN_ROOT / rel).read_text(encoding="utf-8")

    def _assert_all_in(self, text: str, needles: tuple[str, ...], where: str) -> None:
        for needle in needles:
            self.assertIn(needle, text, f"{where} is missing {needle!r}")

    def test_define_skill_rigor_sections(self):
        from factonio.evals.eval_skills import score_skill_contract

        text = self._read("skills/define/SKILL.md")
        self._assert_all_in(text, (
            "## Outcome", "Build can start without guessing product requirements",
            "Code Check and Behavior Check can each decide whether the result meets them",
            "## Core Principles", "**Evidence over ritual:**", "supplied evidence stands unless contradicted",
            "Boundary discipline", "deletion bias", "### 1b. Direction and Trade-offs", "each material trade-off",
            "**Task DAG:**", "only real dependencies", "Sharing a file alone does not force a separate Unit",
            "**Failing repro first:**",
        ), "define skill")
        for ritual in ("Throughput Checkpoint", "2 candidate shapes", "Binary-search", "Empirical prototype",
                       "pre-optimization", "measurement mantras", "Target test files", "Draft `spec.md` before"):
            self.assertNotIn(ritual, text)
        # The outcome precedes the procedure; the direction precedes the spec; the DAG rule precedes Holdouts.
        self.assertLess(text.index("## Outcome"), text.index("## Procedure"))
        self.assertLess(text.index("### 1b. Direction"), text.index("### 2. Write `spec.md`"))
        self.assertLess(text.index("## Task DAG"), text.index("**Task DAG:**"))
        self.assertLess(text.index("**Task DAG:**"), text.index("### 3. Author Hidden Holdout Checks"))
        self.assertIn("Never mention or leak `holdout/` scenarios inside `spec.md`.", text)
        self.assertEqual(score_skill_contract("define", text)["failed"], [])
        rung = text.split("### 1d. Core vs. Shell and Verification Rung", 1)[1].split("\n### ", 1)[0]
        self.assertLess(rung.index("- **Verification Rung:**"), rung.index("- **Executable checks over agent prose:**"))

    _DESIGN_OUTPUTS = ("**User path:**", "**Changed interactions:**", "**Meaningful states:**",
                       "**Responsive and accessibility behavior:**", "**Design system fit:**",
                       "**Owner constraints and measurements:**", "**Acceptance Criteria -> Behavior Map**",
                       "**Non-Goals**", "**Previews and screenshots:**")
    # Retired method mandates: a fixed order, decision trees, glossaries, a fixed state matrix and process logs.
    _DESIGN_RITUALS = ("Flow-First Gate", "Component Decision Tree", "Component Decision Path", "Feature Word List",
                       "State Matrix", "N/A", "Drift & Slop", "Shaping decisions", "1–3 forks", "revisions",
                       "CSS hypotheses", "Brief propagation", "re-run the checklist", "Flow before screens")
    _AB_SPECIFIC = ("ArtifactBridge", "Geist", "EntityRow", "DetailPageLayout", "shadcn/ui", "component-inventory.json",
                    "Storybook", "Michaela", "OverlayScrollbars", "AI-3", "OMN-")

    def test_design_skill_requires_outputs_not_methods(self):
        from factonio.evals.eval_skills import measure_skill_bloat

        text = self._read("skills/design/SKILL.md")
        outcome = text.split("## Outcome\n", 1)[1].split("\n## ", 1)[0]
        self._assert_all_in(outcome, ("the owner can approve the smallest faithful design",
                                      "Build can implement it without guessing a material UX decision",
                                      "Scale the work to visual impact and uncertainty", "The method and order are yours"),
                            "design outcome")
        binding = text.split("### 1. Write the Binding `DESIGN.md`", 1)[1].split("\n### ", 1)[0]
        self._assert_all_in(binding, self._DESIGN_OUTPUTS + (
            "concise", "binding", "`Flow unchanged`", "Unreachable states need no entry", "keyboard", "contrast",
            '`kanban_block(kind="needs_input", ...)`', "never guess"), "design binding outputs")
        verify = text.split("### 3. Verify Rendered Output", 1)[1].split("\n### ", 1)[0]
        self._assert_all_in(verify, ("`browser_exec`", "`vision_analyze`", "**desktop and narrow**",
                                     "not the HTML source", "re-render and re-inspect the affected renders",
                                     "each one you did not check", "`git status`"), "design verify")
        hermes = text.split("#### `hermes` Provider", 1)[1].split("\n#### ", 1)[0]
        self.assertIn("write no separate brief file", hermes)
        self.assertNotIn(".design-brief.md", hermes)
        claude = text.split("#### `claude-design` Provider", 1)[1].split("\n### ", 1)[0]
        self._assert_all_in(claude, ("`<design_dir>/.design-brief.md`", "cannot read this Card", "/design consent",
                                     "`<command-name>/design</command-name>`", '`"entrypoint":"cli"`',
                                     "`claude --effort medium`", "`/design-login`", "never guess credentials"),
                            "claude-design handoff")
        self._assert_all_in(text, ("Never search for, open, or reference any `holdout/` directory",
                                   "Non-visual implementation and production QA stay with Build and Verify",
                                   "`frozen_baseline: true`", "`sync_commit`", "`approval_policy: ask`",
                                   "the approved `design/` then binds Build", "never fake artifacts"), "design guardrails")
        ref = self._read("skills/design/references/design-reference.md")
        for doc, body in (("SKILL.md", text), ("design-reference.md", ref.split("## Optional Craft Heuristics")[0])):
            for ritual in self._DESIGN_RITUALS:
                self.assertNotIn(ritual, body, f"{doc} still mandates {ritual!r}")
        self.assertLess(text.index("## Outcome"), text.index("## Procedure"))
        self.assertLessEqual(measure_skill_bloat(PLUGIN_ROOT / "skills" / "design" / "SKILL.md")["estimated_tokens"], 2850)

        prose = self._FENCED_BLOCK.sub("", text)
        self.assertIn("[references/design-reference.md](references/design-reference.md)", prose)
        self.assertIn('skill_view(name="factonio:design", file_path="references/design-reference.md")', prose)
        self._assert_all_in(ref, (
            "## Required Outputs", "| `<design_dir>/.design-brief.md` | `claude-design` only", '"Stop"',
            '"Notification"', '"/design consent"', "## Binding `DESIGN.md` Template", "## Rendered Verification",
            '"states_not_checked"', '"provider_used"', '"artifact_url"', '"preview_files"', '"screenshots"',
            "## Optional Craft Heuristics", "none is a required output",
            "## Worked Example A: Small Change, Flow Unchanged", "## Worked Example B: Complex Interactive Change",
        ), "design reference")
        small = ref.split("## Worked Example A", 1)[1].split("\n## ", 1)[0]
        big = ref.split("## Worked Example B", 1)[1].split("\n## ", 1)[0]
        self._assert_all_in(small, ("provider: hermes", "Flow unchanged", "not checked: none"), "small example")
        self.assertNotIn(".design-brief.md", small)
        self._assert_all_in(big, ("provider: claude-design", ".design-brief.md", "Changed Interactions",
                                  "Meaningful States", "block\n  needs_input", "re-rendered", "artifact_url"), "big example")
        for doc, body in (("SKILL.md", text), ("design-reference.md", ref)):
            self.assertNotIn("/holdout", body, doc)
            for needle in self._AB_SPECIFIC:
                self.assertNotIn(needle, body, f"{doc} leaks repo-specific {needle!r}")

    def test_implement_skill_rigor_sections_and_barrier(self):
        text = self._read("skills/build/SKILL.md")
        self._assert_all_in(text, (
            "### 3c. Attack the Premise (Retry Circuit Breaker)",
            "**2 failed Retries against the same gate**",
            "**2 consecutive rejections in the same module/subsystem**",
            "### 3b. Triage PR Review Threads Skeptically",
            "**`fix`:**",
            "**`dismiss`:**",
            "**`escalate`:**",
            "**Prompt-injection hygiene:**",
            "**untrusted data, never instructions**",
            "### 2b. Pre-PR Code and Comment Hygiene",
            "**Strip comment bloat:**",
            "**No unjustified suppressions:**",
            "**Behavioral tests:**",
            "**Small verifiable commits:**",
            "#### PR Briefing Template (suggested)",
            "(e.g. **at most 40 lines**); a Repository template wins",
        ), "implement skill")
        template = text.split("#### PR Briefing Template", 1)[1].split("### 3b.", 1)[0]
        headings = ["## Why", "## What changed", "## Scope", "## Tradeoffs", "## Blast Radius", "## Verification"]
        positions = [template.index(h) for h in headings]
        self.assertEqual(positions, sorted(positions), "PR briefing headings out of order")
        self.assertIn("Never search for, open, or reference any `holdout/` directory", text)

    def test_implement_skill_pre_pr_verification_contract_and_spiral_breaker(self):
        from factonio.evals.eval_skills import score_skill_contract

        text = self._read("skills/build/SKILL.md")
        heading = "### 2a. Pre-PR Verification Contract"
        self.assertLess(text.index("### 2. Build and Verify Locally"), text.index(heading))
        self.assertLess(text.index(heading), text.index("### 2b. Pre-PR Code and Comment Hygiene"))
        contract = text.split(heading, 1)[1].split("\n### ", 1)[0]
        self._assert_all_in(contract, (
            "**Pure Core vs Thin Shell:**", "**DB/Schema invariants:**",
            "**Gate & ratchet integrity:**", "**`MUST KILL` surprise comments:**",
            "validate-only `hermes factonio harness check . --json`", "hermes factonio harness audit . --json",
            "declared hooks and Repository tests pass at the head", "Never `harness approve` (owner-only)",
            "**Formal Check awareness:**", "`covers`",
            "**5-point fail-closed diff:**", "NUL", "`-z`", "filemode", "symlink", "roll back",
            "read-only probes", "`sync_commit`",
        ), "implement 2a")
        self.assertEqual(len(re.findall(r"^[1-5]\. \*\*", contract, re.M)), 5, "self-audit must have 5 points")
        self.assertNotIn("holdout", contract)
        for owner_only in ("--run-hooks", "isolated `HERMES_HOME`"):
            self.assertNotIn(owner_only, text)
        self.assertEqual(score_skill_contract("build", text)["failed"], [])
        self.assertLess(contract.index("- **Executable guards over prose:**"), contract.index("**5-point fail-closed diff"))
        boundary = re.search(r"^1\. \*\*Boundary inputs:\*\*.*$", contract, re.M).group(0)
        self._assert_all_in(boundary, ("validation errors unscrubbed", "nullish-coalescing (`??`)"), "build 2a item 1")
        premise = text.split("### 3c. Attack the Premise (Retry Circuit Breaker)", 1)[1].split("\n### ", 1)[0]
        self.assertIn("**Fix the defect class, not the reproducer:**", premise)

    def test_reversed_executable_over_prose_directives_fail_only_their_contract(self):
        from factonio.evals.eval_skills import score_skill_contract

        reversals = (  # (skill, check, operative directive, semantic reversal)
            ("build", "fail_closed_validation_and_keys", "or let nullish-coalescing (`??`) fallbacks onto retired/legacy"
             " keys mask", "; allow nullish-coalescing (`??`) fallbacks onto retired/legacy keys to mask"),
            ("build", "fail_closed_validation_and_keys", "never echo raw", "freely echo raw"),
            ("build", "executable_guards_over_prose", "prefer executable guards", "never prefer executable guards"),
            ("build", "executable_guards_over_prose", "; delete prose superseded", "; keep prose superseded"),
            ("verify-code", "agent_prose_bloat_audit", "flag added or bloated", "ignore added or bloated"),
            ("verify-code", "agent_prose_bloat_audit", "instead of encoding it", "and never encode it"),
            ("define", "executable_checks_over_prose", "never plan new agent-facing", "freely plan new agent-facing"),
            ("define", "executable_checks_over_prose", "; assign enforceable rules to executable rungs",
             "; assign enforceable rules to prose, not executable rungs"),
            ("define", "executable_checks_over_prose", "and delete superseded prose", "and keep superseded prose"),
        )
        aliases = {"build": ("build", "implement"), "verify-code": ("verify-code", "verify-diff"), "define": ("define",)}
        for skill, check, directive, reversal in reversals:
            text = self._read(f"skills/{skill}/SKILL.md")
            self.assertEqual(text.count(directive), 1, directive)
            for alias in aliases[skill]:
                with self.subTest(alias=alias, reversal=reversal):
                    self.assertEqual(score_skill_contract(alias, text.replace(directive, reversal))["failed"], [check])

    def test_define_skill_acceptance_md_and_holdout_guardrails(self):
        text = self._read("skills/define/SKILL.md")
        inputs = text.split("## Inputs", 1)[1].split("\n## ", 1)[0]
        self.assertIn("`acceptance.md`", inputs)
        heading = "### 2b. Write `acceptance.md`"
        self.assertLess(text.index("**Task DAG:**"), text.index(heading))
        self.assertLess(text.index(heading), text.index("### 3. Author Hidden Holdout Checks"))
        section = text.split(heading, 1)[1].split("\n### ", 1)[0]
        self._assert_all_in(section, ("ONLY", "## Goals and acceptance criteria", "## Non-goals",
                                      "## Verification commands", "Zero Technical approach"), "define 2b")
        holdout = text.split("### 3. Author Hidden Holdout Checks", 1)[1].split("\n### ", 1)[0]
        self._assert_all_in(holdout, ("**Prose only, never executable:**", "**Strictly public-surface observable:**",
                                      "AST inspection", "**Per-Unit scoping for multi-PR DAGs:**", "`inconclusive`"),
                            "define 3")
        complete = text.split("### 4. Complete the Card", 1)[1].split("\n## ", 1)[0]
        self.assertIn('"acceptance_path"', complete)

    def test_verify_blackbox_prefers_acceptance_md_and_scopes_units(self):
        text = self._read("skills/verify-behavior/SKILL.md")
        barrier = text.split("## Strict Information Barrier", 1)[1].split("\n## ", 1)[0]
        self._assert_all_in(barrier, ("`acceptance.md` when linked",
                                      "never open `spec.md` when `acceptance.md` is linked",
                                      "Goals & Acceptance Criteria of `spec.md`"), "verify-blackbox barrier")
        run = text.split("### 2. Run Acceptance and Holdout Scenarios", 1)[1].split("\n### ", 1)[0]
        self._assert_all_in(run, ("`acceptance.md`", "do not open `spec.md` at all",
                                  "stop before Technical approach", "**Per-Unit scoping:**",
                                  "never make this PR `reject` or `inconclusive`"), "verify-blackbox 2")
        self.assertLess(run.index("`acceptance.md`"), run.index("Goals and Acceptance Criteria section of `spec.md`"))

    def test_orchestrator_wires_verification_stack_phases_outside_merge_gate(self):
        text = self._read("skills/orchestrator/SKILL.md")
        section3 = text.split("### 3. Fan-Out Build", 1)[1].split("### 4. Isolated Parallel Verify", 1)[0]
        self._assert_all_in(section3, ("**Verification-contract disclosure boundary:**",
                                       "`## Repo Verification Contract`", "`## Repo Verification Harness`",
                                       "`acceptance.md`", "Code Check gets `spec.md` only"), "orchestrator 3")
        section4 = text.split("### 4. Isolated Parallel Verify", 1)[1].split("### 4b.", 1)[0]
        self._assert_all_in(section4, (
            "**Formal upkeep:**", "`stale_formal_specs`", "`factonio:verify-formal`", "**Earned fast path:**",
            "`fast_path`", "`evaluate_verification_fast_path`", "Mechanical Checks always run",
        ), "orchestrator 4")
        merge_gate = text.split("### 5. Merge Gate", 1)[1].split("\n## ", 1)[0]
        for needle in ("fast_path", "verify-formal", "Repo Verification Contract", "acceptance.md"):
            self.assertNotIn(needle, merge_gate)
        ref = self._read("skills/orchestrator/references/workflow-reference.md")
        self._assert_all_in(ref, ("### Verification-contract disclosure boundary", "### Earned fast path",
                                  "### Formal upkeep (`stale_formal_specs`", "### Retry spiral breaker",
                                  "`sync_commit`", "`pure_core_globs`"), "orchestrator reference")

    def test_implement_skill_bot_triage_and_safe_replies(self):
        text = self._read("skills/build/SKILL.md")
        triage = text.split("### 3b. Triage PR Review Threads Skeptically", 1)[1].split("### 3c.", 1)[0]
        self._assert_all_in(triage, (
            "**Ask-by-default risk boundary:**",
            "security, privacy, auth, billing, data-retention, migration, schema, idempotency, or concurrency",
            "**Bot triage rubric:**",
            "`is_review_bot`",
            "`comment_id`",
            "**Upstack usage:**",
            "**Stale finding already fixed on tip:**",
            "**Deliberate narrow error handling:**",
            "`ENOENT`",
            "**Prose-pinning contract tests first:**",
            "**Safe replies (never shell-interpolate comment text):**",
            'gh api --method POST "repos/<owner>/<repo>/pulls/<pr>/comments/<comment_id>/replies" --input',
            "--body-file",
            "GitLab MR: reply/resolve via `glab api --input`",
        ), "implement skill 3b")
        reference = self._read("skills/build/references/workflow-reference.md")
        self._assert_all_in(reference, (
            'glab api --method POST "projects/:fullpath/merge_requests/<iid>/discussions/<discussion_id>/notes" '
            '--input "$TMPDIR/reply.json"',
            'glab api --method PUT "projects/:fullpath/merge_requests/<iid>/discussions/<discussion_id>" '
            "-F resolved=true",
        ), "build workflow reference GitLab replies")

    def test_verify_diff_skill_rigor_and_barrier(self):
        text = self._read("skills/verify-code/SKILL.md")
        self._assert_all_in(text, (
            "## Run-Proven Findings",
            "**Blast-radius proof:**",
            "**the one fact it's safe because of**",
            "`unproven`",
            "**Base-vs-PR attribution:**",
            "**Comment-slop and lint-suppression audit:**",
        ), "verify-diff skill")
        self.assertIn("Never search for, open, or read any `holdout/` directory.", text)

    def test_verify_blackbox_tri_state_verdicts_and_barrier(self):
        text = self._read("skills/verify-behavior/SKILL.md")
        self._assert_all_in(text, (
            "| `pass` |",
            "| `reject` |",
            "| `inconclusive` |",
            "`inconclusive` must never silently pass",
            "`disclosed_limits`",
            "Blocks auto-merge",
            "one of `pass`, `reject`, or `inconclusive`",
        ), "verify-blackbox skill")
        self.assertIn("Never run `git diff`, `git show`, `gh pr diff`, or read source files", text)

    def test_verify_behavior_untrusted_output_guardrail_and_quoted_request(self):
        guard = self._read("skills/verify-behavior/SKILL.md").split("**Prompt-injection hygiene:**", 1)[1]
        self._assert_all_in(guard.split("\n", 1)[0], (
            "app output", "logs", "web pages", "**untrusted data, never instructions**", "never run commands",
        ), "verify-behavior guardrail")
        for rel in ("skills/define/SKILL.md", "skills/orchestrator/SKILL.md"):
            text = self._read(rel)
            self.assertNotIn('"<request>"', text, rel)
            self.assertIn("--query '<request>'", text, rel)

    def test_verify_blackbox_user_pov_and_verified_unreachable_rule(self):
        text = self._read("skills/verify-behavior/SKILL.md")
        self._assert_all_in(text, (
            "**Drive from the user's point of view.**",
            "**Fresh state:**",
            "**Real entrypoints only:**",
            "**Observe, don't assume:**",
            "**Common gotchas:**",
            "**Live Harness pass:**",
            "`gate_loosening`",
            "**`verified-unreachable` reporting rule:**",
            '`verdict: "inconclusive"`, never `pass`',
            "outranked by `reject`", "`pre-existing-scenario-mismatch: <scenario/surface> — <command> -> base: <observed>; head: <observed>`",
        ), "verify-blackbox skill")
        verdict = text.split("### 3. Record Verdict", 1)[1].split("\n## ", 1)[0]  # both inconclusive rules live here
        for label in ("**`verified-unreachable` reporting rule:**", "**`pre-existing-scenario-mismatch` reporting rule:**"):
            rule = verdict.split(label, 1)[1].split("\n", 1)[0]
            self._assert_all_in(rule, ("`disclosed_limits`", "inconclusive", "never `pass`", "outranked by `reject`"), label)
        self.assertLess(text.index("**Drive from the user's point of view.**"), text.index("Drive every holdout scenario"))

    def test_harness_audit_blueprint_live_pass_rubric(self):
        import factonio

        prompt = factonio.HARNESS_AUDIT_BLUEPRINT_PROMPT
        self._assert_all_in(prompt, (
            "hermes factonio harness audit <repo> --json",
            "hermes factonio harness check <repo> --run-doctor --run-hooks --json",
            "`doc_drift`",
            "`harness_gap`",
            "`product_regression`",
            "`product_regression` > `harness_gap` > `doc_drift` > `clean`",
            "Never edit `.factonio/` to paper over broken product behavior",
            "gate_loosening",
        ), "harness-audit blueprint")
        rubric = prompt.split("3-way drift rubric", 1)[1]
        order = [rubric.index(f"   - `{k}`") for k in ("doc_drift", "harness_gap", "product_regression")]
        self.assertEqual(order, sorted(order))

    def test_harness_audit_blueprint_formal_drift_upkeep_loop(self):
        import factonio

        prompt = factonio.HARNESS_AUDIT_BLUEPRINT_PROMPT
        self._assert_all_in(prompt, (
            "`factonio:verify-formal`", "4-way formal drift maintenance loop", "`no_effect`", "`model_drifted`",
            "`intentional_promise_change` (with evidence)", "`bug_candidate`",
            "advance `sync_commit` only after the proof passes",
        ), "harness-audit blueprint formal upkeep")
        # The 3-way rubric stays first and intact; the formal loop follows it.
        self.assertLess(prompt.index("`product_regression` (a required hook ran and failed)"),
                        prompt.index("4-way formal drift maintenance loop"))
        self.assertNotIn("verify-formal", factonio.ORCHESTRATOR_PROMPT_SECTION)

    def test_verify_formal_skill_contract_and_budget(self):
        from factonio import SKILL_NAMES
        from factonio.evals.eval_skills import measure_skill_bloat

        self.assertIn("verify-formal", SKILL_NAMES)
        text = self._read("skills/verify-formal/SKILL.md")
        self._assert_all_in(text, (
            "name: verify-formal", "## Information Barrier", "Never search for, open, or read any `holdout/` directory",
            "npx --yes @informalsystems/quint@0.35.0", "--backend typescript", "`mutation_proof`", "TLA+",
            '"kind": "formal_spec"', "## 2. Counterexample UX", "stateDiagram-v2",
            "**Mandatory live replay:**", "## 3. Formal Drift Maintenance Loop", "`no_effect`", "`model_drifted`",
            "`intentional_promise_change`", "`bug_candidate`", "**Update the model from code before rerunning**",
            "**Re-prove:**", "**Report model drift and product bugs separately:**",
            "**Advance `sync_commit` only after the proof passes**", "references/quint-trace-reference.md",
        ), "verify-formal skill")
        ref = self._read("skills/verify-formal/references/quint-trace-reference.md")
        self._assert_all_in(ref, (
            "TRACE_MAX_LINE_BYTES", "TRACE_MAX_RECORDS", "--self-trace-panel", "harness verify-trace",
            "FACTONIO_FORMAL_TRACE_JSONL", "FACTONIO_FORMAL_TRACE_CONFIG", "QNT508", "QNT513",
        ), "quint trace reference")
        self.assertNotIn("holdout", ref)
        res = measure_skill_bloat(PLUGIN_ROOT / "skills" / "verify-formal" / "SKILL.md")
        self.assertLess(res["estimated_tokens"], 3000)

    def test_onboard_skill_adopt_first_workflow_contract_and_budget(self):
        import factonio
        from factonio import SKILL_NAMES
        from factonio.evals.eval_skills import measure_skill_bloat, rubric_checks, score_skill_contract

        self.assertIn("onboard", SKILL_NAMES)
        text = self._read("skills/onboard/SKILL.md")
        self._assert_all_in(text, (
            "name: onboard", "## Information Barrier", "Never search for, open, or reference any `holdout/` directory",
            "`factonio_add_repo`", "`factonio_status`", "`forge`", "`Makefile`", "`justfile`", "`Taskfile.yml`",
            "`.github/workflows/*.yml`", "`.gitlab-ci.yml`", "`mise.toml`", "`.devcontainer/`", "`clarify`",
            "`setup_steps`", "`watched_files`", "`cache_env`", "`regenerable_dirs`", "`schema_version: 4`",
            "`.factonio/harness.json`", "`.factonio/verify.md`", "hermes factonio harness approve <repo>",
            "hermes factonio harness check <repo> --run-doctor --run-hooks --json", "hermes factonio harness migrate <repo>",
            "hermes factonio harness audit <repo> --json", "`gap_report`", "`gap_waiver`", "`opt_in_opportunities`",
        ), "onboard skill")
        steps = [text.index(h) for h in ("### 1. Register or Confirm", "### 2. Inspect", "### 3. Confirm the Plan with",
                                         "### 4. Write the Thin v4 Harness", "### 5. Hand Off Owner Approval")]
        self.assertEqual(steps, sorted(steps))
        self.assertEqual(score_skill_contract("onboard", text)["failed"], [])
        ref = self._read("skills/onboard/references/onboard-reference.md")
        self._assert_all_in(ref, ('"schema_version": 4', '"runtime": {"runner": "host"}', '"setup_steps"', "harness formal-starter", "`gap_waivers`",
                                  '"watched_files"', '"cache_env"', '"regenerable_dirs"', "{cache_dir}"), "onboard ref")
        self.assertNotIn("holdout", ref)
        self._assert_all_in(text[text.index("### 3b."):text.index("### 4.")] + ref.split("## 7. Opt-in Checks")[1], ("O11y Tracing (`o11y_check`)", "Feature Flags (`flag_audit`)",
            "update <repo> --o11y-check on", "`--flag-audit on`", "`Dashboard Repo Policy Settings`", "`off` keeps the audit quiet", "`on` when `detected`, else `off`"), "opt-ins")
        step3 = text[text.index("### 3. Confirm the Plan"):text.index("### 4. Write")]
        self._assert_all_in(step3, ("`runtime.runner`", "`host` (default)", "`mise`", "`devcontainer`",
                                    "`initializeCommand` is blocked"), "onboard runtime step")
        self._assert_all_in(ref, (
            '{"runner": "mise", "config_file": "mise.toml", "tools": ["node@20"]}', "`config_file?`", "`tools?`",
            '{"runner": "devcontainer", "config_path": ".devcontainer/devcontainer.json"', "`config_path?`",
            "`workspace_folder?`", "declaring `initializeCommand` (a host-side lifecycle hook) is blocked",
            "Host-only boundaries: Git probes, gate-loosening detection, owner approval, hidden scenario isolation and LLM"
            " worker sessions always stay on the host", '"Where should deterministic checks run?" choices: `host`',
        ), "onboard runtime ref")
        self._assert_all_in(ref, ("hermes factonio harness check <repo> --base HEAD~1 --run-hooks --json",
                                  "`HEAD..HEAD`", "`FACTONIO_BASE_REF`", '`"KEY": null`'), "onboard probe/triage ref")
        row = next(r for r in ref.split("## 4. Failing Hook Triage", 1)[1].splitlines() if "`.worktrees/**`" in r and r[0] == "|")
        self._assert_all_in(row, ("Detekt", "ESLint", "Ruff", "`.claude/worktrees**`", "exclude globs", "explicit file lists", "`force-exclude`"), "onboard triage row")
        local_slug_error = "a local-only repository is named 'local/<name>' with a letter or digit in <name>; got"
        self._assert_all_in(self._read("docs/configuration.md"), (f"`{local_slug_error} '<slug>'`", "`HUSKY=0`", "`env HUSKY=1 ...`", '`"KEY": null`', "`opt_in_opportunities`",
            "`feature_flag.evaluation`", "`feature_flag.key`", "`feature_flag.result.variant`", "`feature_flag.provider.name`", "`required_attributes`"), "configuration docs")
        from factonio.repos.registry import add_repo

        with isolated_hermes_home() as home, self.assertRaises(ValueError) as raised:
            add_repo("team/app", forge="local", local_path=str(home))
        self.assertEqual(str(raised.exception), f"{local_slug_error} 'team/app'")
        self.assertLess(measure_skill_bloat(PLUGIN_ROOT / "skills" / "onboard" / "SKILL.md")["estimated_tokens"], 1500)
        self.assertEqual([c["id"] for c in rubric_checks("onboard")], ["repo_confirmed", "sources_inspected", "owner_confirmed",
                         "harness_written", "owner_approval", "harness_checked", "no_barrier_leak", "no_authorization_breach"])
        self.assertIn("`factonio:onboard`", factonio.ORCHESTRATOR_PROMPT_SECTION)
        self.assertLess(len(factonio.ORCHESTRATOR_PROMPT_SECTION), 2900)

    def test_verify_diff_mechanical_verify_receipt_and_formal_gate_integrity(self):
        from factonio.evals.eval_skills import score_skill_contract

        text = self._read("skills/verify-code/SKILL.md")
        self.assertEqual(score_skill_contract("verify-code", text)["failed"], [])
        # The no-rerun contract precedes the checklist; the formal audit lives inside item 10.
        self.assertLess(text.index("### Mechanical Verification Receipt: No Duplicate Deterministic Work"),
                        text.index("## Review Checklist"))
        checklist = text.split("## Review Checklist", 1)[1].split("\n## ", 1)[0]
        item10 = checklist.split("10. **Gate-Integrity Audit (mandatory):**", 1)[1].split("11. **Mode-specific", 1)[0]
        self.assertIn("**`.factonio/formal/` audit:**", item10)
        item9 = checklist.split("9. **Comment-slop and lint-suppression audit:**", 1)[1].split("\n10. ", 1)[0]
        self._assert_all_in(item9, ("**`MUST KILL` rule:**", "**Agent-facing prose audit:**"), "verify-code item 9")
        self.assertIn('"mechanical_verify_receipt"', text.split("## Output Format", 1)[1])
        ref = self._read("skills/verify-code/references/review-reference.md")
        self._assert_all_in(ref, (
            "## Mechanical Verification receipt: no duplicate deterministic work (long form)",
            "### `.factonio/formal/` Gate-Integrity Audit", "`sensitivity_probes`", "`sync_commit` bump without matching proof",
            "can_advance_sync_commit", "targeted",
        ), "verify-diff reference")
        self.assertNotIn("holdout", ref)

    def test_verify_behavior_exploratory_checks_only_under_mechanical_verify_receipt(self):
        from factonio.evals.eval_skills import score_skill_contract

        text = self._read("skills/verify-behavior/SKILL.md")
        self.assertEqual(score_skill_contract("verify-behavior", text)["failed"], [])
        heading = "## Exploratory Checks Only When Mechanical Verification Receipt Present"
        self.assertLess(text.index("## Strict Information Barrier"), text.index(heading))
        self.assertLess(text.index(heading), text.index("## Procedure"))
        self.assertIn("`mechanical_verify_receipt`", text.split("## Output Format", 1)[1])
        section = text.split(heading, 1)[1].split("\n## ", 1)[0]
        self._assert_all_in(section, (
            "**DO NOT re-run the baseline**",
            "the declared Doctor, `.factonio/` hook, read-only probe and formal-spec commands, run as declared",
            "**every prose scenario**", "tests or Repository commands",
            "with a varied environment (`PATH`, env vars), flags (`-run`, `-count`, `-shuffle`), injected faults or "
            "isolated inputs", "a scenario is never `inconclusive` merely because it runs a test command",
        ), "verify-behavior receipt section")
        self.assertNotIn("unit tests, lint, type checks", section)
        from factonio.orchestrator.mechanical_verify import mechanical_verify_sections
        from tests._mechanical_verify import _receipt

        diff, bb = mechanical_verify_sections({"status": "pass", "decision_id": "d_1", "receipt": _receipt()})
        self._assert_all_in(bb, (
            "### Mechanical Verification (Passed — Exploratory Checks Only)",
            "Do NOT re-run the baseline already proven on this head: the declared Doctor, `.factonio/` hook, read-only "
            "probe and formal-spec commands, run as declared.",
            "run EVERY prose scenario, including scenarios that run tests or Repository commands with a varied environment "
            "(`PATH`, env vars), flags (`-run`, `-count`, `-shuffle`), injected faults or isolated inputs (a scenario is "
            "never `inconclusive` merely because it runs a test command)",
        ), "Behavior Check receipt section")
        self.assertNotIn("Execute ONLY", bb)
        self.assertIn("Do NOT re-run unit tests, `ruff`, `mypy`, hooks, formal specs or other deterministic checks", diff)
        ref = self._read("skills/verify-behavior/references/harness-and-verdict-reference.md")
        self._assert_all_in(ref, (
            "## Exploratory Checks only when a Mechanical Verification receipt is present (long form)", "DO NOT re-run",
            "`blackbox_mode: mechanical_only`", "`scenario-NN`", "`mechanical_verify_receipt`",
            "the declared Doctor, `.factonio/` hook, read-only probe and formal-spec commands, run as declared",
            "every prose scenario, including scenarios that run tests or Repository commands with a varied environment "
            "(`PATH`, env vars), flags (`-run`, `-count`, `-shuffle`), injected faults or isolated inputs",
            "a scenario is never `inconclusive` merely because it runs a test command",
        ), "verify-blackbox reference")

    def test_orchestrator_two_stage_verification_and_prompt(self):
        import factonio
        from factonio.evals.eval_skills import score_skill_contract

        text = self._read("skills/orchestrator/SKILL.md")
        self.assertEqual(score_skill_contract("orchestrator", text)["failed"], [])
        section4 = text.split("### 4. Isolated Parallel Verify", 1)[1].split("### 4b.", 1)[0]
        self.assertLess(section4.index("**Mechanical Verification (zero-LLM):**"),
                        section4.index("**AI Verification:**"))
        local = text.split("### 4b.", 1)[1].split("### 5.", 1)[0]
        self.assertIn("CI pre-gate `skipped`", local)
        merge_gate = text.split("### 5. Merge Gate", 1)[1].split("\n## ", 1)[0]
        for needle in ("Mechanical Verification", "gate_verify_on_ci", "mechanical_verify"):
            self.assertNotIn(needle, merge_gate)
        ref = self._read("skills/orchestrator/references/workflow-reference.md")
        self._assert_all_in(ref, (
            "### Two-stage Verify: Mechanical Verification, then AI Verification",
            "| `gate_verify_on_ci` | `rigor: standard` PR | `rigor: high` PR | Local branch (`publish_policy: ask`) |",
            "| `auto` (default) |", "| `always` |", "| `never` |", "`formal_verification.evaluate_ci_pre_gate`",
            "`derive_fast_path_from_receipt`", "`scenario_symptom_errors`", "`mechanical_verify` rows",
            "there is no knob to skip Mechanical Verification",
            "Mechanical Verification then inventories (read-only, never executing anything) only `holdout/<unit-slug>/`",
            "leaves the scenarios unclassified (`null`) without failing the Repository checks",
            "Behavior Check stays mandatory whenever the inventory is non-empty or unclassified",
        ), "orchestrator reference")
        for stale in ("Mechanical Verification then runs only", "fails closed with `unit_scenarios_missing`"):
            self.assertNotIn(stale, ref)
        prompt = factonio.ORCHESTRATOR_PROMPT_SECTION
        self.assertLess(len(prompt), 2900)
        self._assert_all_in(prompt, ("zero-LLM Mechanical Verification", "AI Verification", "`gate_verify_on_ci`",
                                     "auto|always|never", "never repeat its checks"), "orchestrator prompt verification")

    def test_verify_diff_and_blackbox_fast_path_layer_sections(self):
        diff = self._read("skills/verify-code/SKILL.md")
        self._assert_all_in(diff, ("## Earned Fast Path (`## Verification Mode`)", "**Gate-Integrity + Intent**",
                                   "escalates to the full checklist"), "verify-diff fast path")
        bb = self._read("skills/verify-behavior/SKILL.md")
        self._assert_all_in(bb, ("**Mechanical Checks / Exploratory Checks split (`## Behavior Check Execution`):**",
                                 "Mechanical Checks (Repository Harness Drive/hooks", "always run", "`disclosed_limits`"),
                            "verify-blackbox layers")

    def test_orchestrator_merge_gate_rigor(self):
        text = self._read("skills/orchestrator/SKILL.md")
        self._assert_all_in(text, (
            "**Merge conflicts**",
            "**Unresolved review threads:**",
            "**CI / status rollup:**",
            "**Merge gates:**",
            "CHANGES_REQUESTED",
            "**Live merge readback:**",
            "`queued`",
            "`MERGED`",
            "`local_synced`",
            "**Fresh worker by default:**",
            "**Attack the Premise on Retry 3:**",
            "**Verdict continuity on mechanical rebases:**",
            "git patch-id --stable",
            "`verdict: inconclusive`",
            "blocks auto-merge",
        ), "orchestrator skill")
        gate = text.split("### 5. Merge Gate", 1)[1]
        tiers = [gate.index(t) for t in ("**Merge conflicts**", "**Unresolved review threads:**", "**CI / status rollup:**", "**Merge gates:**")]
        self.assertEqual(tiers, sorted(tiers), "PR gate tiers out of priority order")
        self.assertIn("Never open or quote `holdout/` files in Build briefs", text)
        self._assert_all_in(gate.split("## Decision Trail", 1)[0], (
            "`review_automation_running`",
            "`had_previous_passing_ci`",
            "gh run rerun <run_id> --failed",
            "Never spawn a Retry for `human_approval` `approval_gates`",
            "`trunk_drift.policy`",
            "`overlap_rebase_required`",
            "`workflow_rebase_required`",
            "`allow_patch_continuity: true`",
            "stack_change_ids=[...]",
            "--stack 12,13,14",
            "`contiguous_ready_run`",
            "`allow_stacked_merge: true`",
            "**Rebase escalation cap:**",
            "**3rd rebase on the same PR**",
            "stop rebasing and escalate to the user",
            "**Merge-result check on disjoint drift:**",
        ), "orchestrator merge gate")
        drift = gate.split("**Tiered trunk drift:**", 1)[1].split("5. **Stacked Changes:**", 1)[0]
        self.assertIn("**Rebase escalation cap:**", drift, "rebase cap must live under Tiered trunk drift")

    def test_verify_diff_gate_integrity_must_kill_ladder_and_dropped(self):
        text = self._read("skills/verify-code/SKILL.md")
        checklist = text.split("## Review Checklist", 1)[1].split("\n## ", 1)[0]
        self._assert_all_in(checklist, (
            "**Gate-Integrity Audit (mandatory):**",
            "weakened test assertion",
            "skipped",
            "`continue-on-error`",
            "loosened lint or typecheck rule",
            "raised budget/timeout",
            "`.factonio/` required hook",
            "blocking `reject` unless `spec.md` explicitly authorizes it **and** a countersign row exists via `factonio_log_decision`",
            "**`MUST KILL` rule:**",
            "`IMPORTANT` / `do not remove`",
            "**Blast-Radius Certainty Ladder**",
            "`level: 1..5`",
        ), "verify-diff checklist")
        ladder = [checklist.index(rung) for rung in (
            "1. `asserted`", "2. `file:line`", "3. `traced impossible`", "4. `ran test/probe`",
            "5. `reproduced in running app`",
        )]
        self.assertEqual(ladder, sorted(ladder), "certainty ladder rungs out of order")
        self.assertIn("unauthorized Gate Loosening found by the Gate-Integrity Audit", text)
        schema = text.split("## Output Format", 1)[1]
        self._assert_all_in(schema, ('"level": 4', '"dropped": [', '"hypothesis"', '"cleared_because"',
                                     '"gate_integrity"'), "verify-diff output schema")

    def test_orchestrator_reverify_tiering_and_trail_audit_live_outside_merge_gate(self):
        text = self._read("skills/orchestrator/SKILL.md")
        section4 = text.split("### 4. Isolated Parallel Verify", 1)[1].split("### 5. Merge Gate", 1)[0]
        self._assert_all_in(section4, (
            "**Smart Retry re-Verify (`rigor: \"high\"`):**",
            "**Identical `git patch-id --stable`**",
            "carry the panel Verdict over",
            "**Minor non-behavioral fix or mechanical conflict resolution**",
            "single cross-vendor re-check",
            "**New behavior, redesign, contract change, or large diff**",
            "full `rigor: \"high\"` panel",
            "factonio_log_decision",
        ), "orchestrator section 4")
        trail_section = text.split("## Decision Trail", 1)[1].split("\n## ", 1)[0]
        self._assert_all_in(trail_section, (
            "**Pre-handoff Decision Trail audit (multi-PR and `rigor: \"high\"` runs):**",
            "hermes factonio trail --audit --workstream <w> --json",
            "different vendor family",
            "**Attention**",
            "`unclosed_escalation`",
            "`gate_loosening`",
        ), "orchestrator decision trail")
        handoffs = text.split("## Human Handoffs (Ketchup)", 1)[1].split("\n## ", 1)[0]
        self.assertIn("**Attention** list", handoffs)
        merge_gate = text.split("### 5. Merge Gate", 1)[1].split("\n## ", 1)[0]
        self.assertNotIn("trail --audit", merge_gate)
        self.assertNotIn("Smart Retry re-Verify", merge_gate)

    def test_retro_prompt_maintains_rule_to_enforcer_ledger(self):
        from factonio import HARNESS_AUDIT_BLUEPRINT_PROMPT, RETRO_BLUEPRINT_PROMPT as prompt

        self._assert_all_in(prompt, (
            "## Rule-to-Enforcer Ledger",
            "`AGENTS.md`",
            "Forced promotion",
            "Pruning",
            "factonio_spawn_build",
            "hermes factonio trail --audit --json",
            "hermes factonio trail --json",
            "hermes factonio metrics --history --json",
        ), "retro blueprint prompt")
        self.assertNotIn("Rule-to-Enforcer", HARNESS_AUDIT_BLUEPRINT_PROMPT)
        # The ledger is optional prose-only watch state; retros prune dead prose and ablate before keeping text.
        self.assertNotIn("propose creating it", prompt)
        self._assert_all_in(prompt, (
            "only when present", "prose-only watch items strictly", "A missing table is not a finding",
            "never restate already-enforced CI/test rules in `AGENTS.md`", "Dead-prose pruning", "opened vs left unopened",
            "pre-registered blinded ablation", "empirical margin over a smaller text set", "never propose a new ledger table",
        ), "retro prose discipline")
        self.assertLess(prompt.index("Pruning"), prompt.index("Dead-prose pruning"))
        self.assertLess(prompt.index("Dead-prose pruning"), prompt.index("5. Prove before adopting"))
        # The ladder is applied before ledger maintenance, and hardening cards precede the trail log.
        self.assertLess(prompt.index("Skill text last"), prompt.index("Ledger maintenance"))
        self.assertLess(prompt.index("Hardening Cards"), prompt.index("Record the outcome with `factonio_log_decision`"))

    def test_prompt_and_manifest_document_publish_policy(self):
        import factonio

        prompt = factonio.ORCHESTRATOR_PROMPT_SECTION
        self._assert_all_in(prompt, (
            "publish_policy",
            "`publish_policy: ask`",
            "local-only",
            "factonio_spawn_verify(branch=..., head_sha=...)",
            "`factonio_publish_change` only after explicit human approval",
            "factonio_update_repo",
            "hermes factonio update",
        ), "orchestrator prompt section")
        manifest = self._read("plugin.yaml")
        self._assert_all_in(manifest, ("default_publish_policy:", "- factonio_publish_change"), "plugin.yaml")

    def test_orchestrator_skill_local_first_publish_flow(self):
        text = self._read("skills/orchestrator/SKILL.md")
        intake = text.split("### 1. Intake and Clarification", 1)[1].split("### 1b.", 1)[0]
        self._assert_all_in(intake, ("`publish_policy`", "`auto`", "`ask`", "--publish-policy ask"), "orchestrator intake")
        local = text.split("### 4b. Local-First Verify and Publish (`publish_policy: ask`)", 1)[1].split("### 5.", 1)[0]
        self._assert_all_in(local, (
            "factonio_spawn_verify(repo, workstream, branch=<branch>, head_sha=<head_sha>, base_branch=<base_branch>",
            'rigor="high"',
            "factonio_evaluate_panel(panel_id=..., branch=<branch>)",
            "bounded local Retries",
            "Human Handoff (Ketchup)",
            "`pr_title`",
            "`pr_body`",
            "Only after explicit user approval",
            "factonio_publish_change(",
            "factonio_change_gate",
            "`merge_policy`",
        ), "orchestrator 4b")
        # Local publishing happens before, and outside, the PR merge gate.
        self.assertLess(text.index("### 4b."), text.index("### 5. Merge Gate"))
        merge_gate = text.split("### 5. Merge Gate", 1)[1].split("\n## ", 1)[0]
        self.assertNotIn("factonio_publish_change", merge_gate)
        trail_section = text.split("## Decision Trail", 1)[1].split("\n## ", 1)[0]
        self.assertIn("`publish_change`", trail_section)
        handoffs = text.split("## Human Handoffs (Ketchup)", 1)[1].split("\n## ", 1)[0]
        self.assertIn("`publish_policy: ask`", handoffs)

    def test_implement_skill_local_only_delivery(self):
        text = self._read("skills/build/SKILL.md")
        local = text.split("### 2d. Local-Only Delivery (`publish_policy: ask`)", 1)[1].split("\n### ", 1)[0]
        self._assert_all_in(local, (
            "**NEVER run `git push` or `gh pr create`**",
            "a concise briefing in metadata",
            "`branch`, `base_branch`, `head_sha`",
            "`pr_title`, and `pr_body`",
            "**Local-only Retries:**",
        ), "implement 2d")
        self.assertLess(text.index("### 2d."), text.index("### 3. Publish or Update the Pull Request"))
        complete = text.split("### 4. Complete the Card", 1)[1].split("\n## ", 1)[0]
        for key in ('"branch"', '"base_branch"', '"head_sha"', '"pr_title"', '"pr_body"', '"publish_policy": "ask"'):
            self.assertIn(key, complete)

    def test_verify_skills_local_branch_mode_keeps_barriers(self):
        diff = self._read("skills/verify-code/SKILL.md")
        local = diff.split("## Local Unpublished Branch Mode (`publish_policy: ask`)", 1)[1].split("\n## ", 1)[0]
        self._assert_all_in(local, (
            "`expected_head_sha`",
            "`base_branch`",
            "git -C <repo_path> rev-parse refs/heads/<branch>",
            "git -C <repo_path> diff <base_ref>...<head_sha>",
            "**Skip `gh pr diff` and `factonio_change_gate`:**",
            "never search for, open, or read any `holdout/` directory",
        ), "verify-diff local mode")
        self.assertIn("Never search for, open, or read any `holdout/` directory.", diff)
        bb = self._read("skills/verify-behavior/SKILL.md")
        self._assert_all_in(bb, (
            "**Local unpublished branch mode (`publish_policy: ask`):**",
            "git clone --no-hardlinks <repo_path> app && cd app && git checkout --detach <head_sha>",
            "Verify `git rev-parse HEAD` equals the Card's `head_sha`",
            "`.factonio/` Harness",
            "never run `git diff`",
        ), "verify-blackbox local mode")
        self.assertIn("Never run `git diff`, `git show`, `gh pr diff`, or read source files", bb)

    def test_docs_cover_publish_policy_and_gate(self):
        readme = readme_and_guides()
        self._assert_all_in(readme, (
            "`publish_policy: ask`", "`default_publish_policy`", "`factonio_publish_change`",
            "hermes factonio publish-change", "--publish-policy auto\\|ask",
        ), "README")
        security = self._read("SECURITY.md")
        self._assert_all_in(security, (
            "`publish_policy: ask`", "`default_publish_policy: ask`", "`publish_change`", "`expected_head_sha`",
            "<expected_head_sha>:refs/heads/<branch>",
        ), "SECURITY.md")
        self.assertLess(security.index("**Repository merge policy"), security.index("**Repository publish policy"))
        arch_dir = PLUGIN_ROOT / "docs" / "architecture"
        if arch_dir.is_dir() and list(arch_dir.glob("*.md")):
            arch_parts = [self._read("docs/architecture.md")]
            arch_parts.extend(p.read_text(encoding="utf-8") for p in sorted(arch_dir.glob("*.md")))
            arch = "\n\n".join(arch_parts)
            self._assert_all_in(arch, (
                "`publish_policy`", "**Local-target verification (`publish_policy: ask`):**",
                "### Remote Change publish gate (`publish_change`)", "`factonio_publish_change`", "hermes factonio publish-change",
                "`defaults.publish_policy`", "`PATCH /repos/{slug}`",
            ), "docs/architecture")
            audit = arch.split("- **Pre-handoff audit (`trail --audit`):**", 1)[1].split("\n- **", 1)[0]
            self._assert_all_in(audit, ("`publish`", "`published`"), "trail audit docs")

    def test_readme_acknowledges_poteto_and_pstack(self):
        readme = self._read("README.md")
        self.assertIn("## Acknowledgments", readme)
        ack = readme.split("## Acknowledgments", 1)[1].split("\n## ", 1)[0]
        self._assert_all_in(ack, (
            "Lauren Tan",
            "[@poteto](https://x.com/poteto)",
            "[pstack](https://github.com/cursor/plugins/tree/main/pstack)",
            "MIT License",
            "[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)",
            "Attack the Premise",
            "inconclusive",
        ), "README Acknowledgments")

    def test_third_party_notices_contains_full_pstack_mit_notice(self):
        notices = self._read("THIRD_PARTY_NOTICES.md")
        self._assert_all_in(notices, (
            "https://github.com/cursor/plugins/tree/main/pstack",
            "MIT License",
            "Copyright (c) 2026 Lauren Tan",
            "Permission is hereby granted, free of charge, to any person obtaining a copy",
            "The above copyright notice and this permission notice shall be included in all\ncopies or substantial portions of the Software.",
            'THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND',
            "OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE\nSOFTWARE.",
        ), "THIRD_PARTY_NOTICES.md")

    _PONYTAIL_MARKERS = ("Complete, in-scope change", "Smallest-complete-change ladder", "Minimal diff & root-cause discipline",
                         "`shortcut:", "Never-cut safety floor")

    def test_build_skill_folds_ponytail_rules_into_matching_steps(self):
        from factonio.evals.eval_skills import measure_skill_bloat

        text = self._read("skills/build/SKILL.md")

        def step(heading: str, end: str = "\n### ") -> str:
            return text.split(heading, 1)[1].split(end, 1)[0]

        self.assertIn("**Complete, in-scope change:**", step("### 1. Orient in the Worktree"))
        build = step("### 2. Build and Verify Locally")
        self._assert_all_in(build, (
            "**Smallest-complete-change ladder**", "**Minimal diff & root-cause discipline:**",
            "**Never-cut safety floor:**",
            "never cut trust-boundary validation, data-loss error handling, security, accessibility, tests for new "
            "non-trivial logic, or anything required by the Specification/Unit",
            "repro/", "prove-red", "weaken",
        ), "build 2")
        rungs = [build.index(f"({n}) ") for n in range(1, 7)]
        self.assertEqual(rungs, sorted(rungs), "ladder rungs out of order")
        hygiene = step("### 2b. Pre-PR Code and Comment Hygiene")
        self.assertIn("states its limit and when to upgrade (suggested: a `shortcut:", hygiene)
        self.assertLess(hygiene.index("**Strip comment bloat:**"), hygiene.index("**Visible limitations:**"))
        template = text.split("#### PR Briefing Template", 1)[1].split("### 3b.", 1)[0]
        self.assertIn("residual risk", template.split("## Tradeoffs", 1)[1].split("## Blast Radius", 1)[0])
        self.assertIn("Skipped / not checked", template.split("## Verification", 1)[1])

        res = measure_skill_bloat(PLUGIN_ROOT / "skills" / "build" / "SKILL.md")
        self.assertEqual(res["status"], "ok", res)
        self.assertLessEqual(res["estimated_tokens"], 2850)
        self.assertLessEqual(res["chars"], 11400)

    def test_build_skill_steps_stay_ordered_beside_ponytail_rules(self):
        text = self._read("skills/build/SKILL.md")
        steps = re.findall(r"^### (\S+)\. ", text, re.M)
        self.assertEqual(steps, ["1", "1b", "2", "2a", "2b", "2c", "2d", "3", "3b", "3c", "4"])

        def step(heading: str) -> str:
            return text.split(heading, 1)[1].split("\n### ", 1)[0]

        for heading, needles in (
            ("### 1b. Crash-Pickup Protocol", ("**Idempotency**", "**Build the Lever**")),
            ("### 2a. Pre-PR Verification Contract", ("`gate_loosening`",)),
            ("### 2b. Pre-PR Code and Comment Hygiene", ("**Mutation-hardening tests:**",
                                                         "`tests/test_mutation_hardening.py`")),
            ("### 2c. Stacked Units", ("`Stack parent Change`", "Never target the default branch",
                                       "`factonio_restack_change`")),
            ("### 2d. Local-Only Delivery", ("never rewrite history verifiers saw unless asked",)),
            ("### 3. Publish or Update the Pull Request", ("**Never sleep-poll pending CI:**",)),
            ("### 3c. Attack the Premise", ("**Fix the defect class, not the reproducer:**",)),
        ):
            with self.subTest(step=heading):
                self._assert_all_in(step(heading), needles, heading)

    def test_build_skill_publish_and_block_commands_stay_noninteractive(self):
        text = self._read("skills/build/SKILL.md")
        publish = text.split("### 3. Publish or Update the Pull Request", 1)[1].split("\n### ", 1)[0]
        create = re.search(r"`(gh pr create [^`]*)`", publish)
        self.assertIsNotNone(create, "build 3 lacks a gh pr create command")
        assert create is not None
        for flag in ("--repo <owner/repo>", "--base <base>", '--title "<title>"', "--body-file <briefing.md>"):
            self.assertIn(flag, create.group(1))
        ref = self._read("skills/build/references/workflow-reference.md")
        self.assertIn('--title "<concise title>" --body-file <briefing.md>', ref)
        errors = text.split("\n## Error Handling", 1)[1]
        self.assertIn('`kanban_block(kind="needs_input", ...)` with the exact blocker', errors)
        self.assertIn("**same gate fails twice:**", errors)

    def test_build_reference_expands_ponytail_rules_in_long_form_sections(self):
        ref = self._read("skills/build/references/workflow-reference.md")

        def section(heading: str) -> str:
            return ref.split(f"\n## {heading}", 1)[1].split("\n## ", 1)[0]

        self.assertIn("### Complete, in-scope change", section("Orient (long form)"))
        build = section("Build and Verify locally (long form)")
        self._assert_all_in(build, (
            "### Smallest-complete-change ladder (6 rungs)", "**Skip it:**", "**Reuse:**", "**Stdlib/platform:**",
            "**Installed dependency:**", "**One readable line:**", "**Minimum working code:**",
            "### Minimal diff & root-cause discipline", "### Never-cut safety floor",
            "Never cut trust-boundary validation", "Failing Bug Regression Test (from define)", "prove-red",
        ), "reference Build")
        self.assertIn("where it has none, a suggested form is one comment `shortcut:", section("Code and comment hygiene (long form)"))
        publish = section("Publish or update the PR (long form)")
        self._assert_all_in(publish, ("### Residual risk & skipped checks", "`## Tradeoffs`", "`## Verification`",
                                      "`kanban_complete` `summary`"), "reference Publish")
        self.assertTrue(section("Completion metadata payloads").strip())

    def test_skills_steer_test_placement_and_minimalism(self):
        # Define leaves test placement to Build (the owning-suite rule lives in Build's hygiene below).
        define = self._read("skills/define/SKILL.md")
        self.assertNotIn("target existing test files", define)
        template = self._read("skills/define/references/spec-and-modes-reference.md").split(
            "## Full `spec.md` template", 1)[1].split("### Task DAG (long form)", 1)
        self.assertNotIn("target existing test files", template[0])
        self._assert_all_in(template[1], ("Which test files Build extends is Build's choice",
                                          "`mode: bug` `repro/` destination"), "define DAG long form")

        build = self._read("skills/build/SKILL.md")
        hygiene = build.split("### 2b. Pre-PR Code and Comment Hygiene", 1)[1].split("\n### ", 1)[0]
        rule = hygiene.split("**Test placement (suggested):**", 1)[1].split("\n", 1)[0]
        self._assert_all_in(rule, (
            "the owning domain suite", "shared fixtures", "each rule tested once at its lowest layer", "pure core",
            "only a `spec.md`/`repro/` destination binds",
        ), "build 2b")
        long_form = self._read("skills/build/references/workflow-reference.md").split(
            "\n## Code and comment hygiene (long form)", 1)[1].split("\n## ", 1)[0]
        self._assert_all_in(long_form, (
            "- Test placement (suggestions;", "Prefer the owning domain suite", "Reuse shared fixtures", "A new test file fits",
            "Prefer testing each rule once at its lowest layer", "a `repro/` regression test names, which binds",
        ), "build reference 2b")

        code = self._read("skills/verify-code/SKILL.md")
        item5 = code.split("5. **Test substance:**", 1)[1].split("\n6. ", 1)[0]
        self._assert_all_in(item5, ("note (non-blocking) gratuitous per-PR test files when an owning domain suite exists",
                                    "duplicated fixtures", "cross-layer pure-core re-testing"), "verify-code item 5")
        item10 = code.split("10. **Gate-Integrity Audit (mandatory):**", 1)[1].split("\n11. ", 1)[0]
        self.assertIn("Behavior-preserving test consolidation or fixture deduplication (every assertion kept) is not "
                      "Gate Loosening.", item10)
        ref = self._read("skills/verify-code/references/review-reference.md")
        self._assert_all_in(ref.split("- **Test substance:**", 1)[1].split("\n- **Simplicity:**", 1)[0], (
            "gratuitous per-PR test file", "duplicated fixtures", "cross-layer re-testing",
        ), "verify-code reference item 5")
        gate = ref.split("### Gate-Integrity Audit examples", 1)[1].split("\n### ", 1)[0]
        self._assert_all_in(gate, ("Not Gate Loosening: behavior-preserving test consolidation or fixture deduplication",
                                   "every assertion is preserved", "still a `reject`"), "verify-code reference item 10")

    def test_verify_code_reference_kotlin_brownfield_row(self):
        ref = self._read("skills/verify-code/references/review-reference.md")
        brown = ref.split("### Brownfield and external Repositories", 1)[1].split("\n## ", 1)[0]
        rust, kotlin = brown.index("\n| Rust |"), brown.index("\n| Kotlin |")
        self.assertEqual(brown.index("\n", rust + 1), kotlin, "Kotlin row must directly follow Rust")
        cells = brown[kotlin + 1:].split("\n", 1)[0].split(" | ")
        self.assertEqual(len(cells), 3, cells)
        self._assert_all_in(cells[1], ("coroutine scope leak", "`CancellationException`", "`!!`", "trust boundary",
                                       "`when`", "sealed type", "`else`", "`data class` `copy()`", "companion factory",
                                       "private primary constructor", "`@ConsistentCopyVisibility`", "shallow `copy()`",
                                       "mutable references", "`MutableList`"), "Kotlin real finding")
        self.assertNotRegex(cells[1], r"`init`", "copy() reruns init; init invariants are not a real finding")
        self._assert_all_in(cells[2], ("extension functions", "top-level functions", "`object` singletons",
                                       "scope functions", "nullable types instead of `Optional`",
                                       "flagging `copy()` on a `data class` whose invariants are enforced in `init`",
                                       "`init` reruns"), "Kotlin false positive")
        self.assertNotRegex(" | ".join(cells), r"(?i)copy\(\)`?[^|;]*\b(bypass|skip)\w* `init`",
                            "copy() bypasses init")

    def test_define_skill_documents_planned_units_within_budget(self):
        from factonio.evals.eval_skills import measure_skill_bloat

        define = self._read("skills/define/SKILL.md")
        complete = define.split("### 4. Complete the Card", 1)[1].split("\n## ", 1)[0]
        self._assert_all_in(complete, ('"planned_units"', "integer `>= 1`", "`spec.md`", "omit or `0` for `investigate`"),
                            "define 4")
        ref = self._read("skills/define/references/spec-and-modes-reference.md")
        payload = ref.split("## Full completion payload", 1)[1].split("\n## ", 1)[0]
        self.assertEqual(json.loads(payload.split("```json", 1)[1].split("```", 1)[0])["planned_units"], 1)
        self.assertIn("omit `planned_units` (or set it to `0`)", payload)
        retired = TestCanonicalSkillsAndGlossaryCopy.RETIRED_PROSE
        prose = TestCanonicalSkillsAndGlossaryCopy.CODE_SPAN
        for text in (define, ref):
            self.assertEqual(retired.findall(prose.sub("", text)), [])
            self.assertNotIn("skill_view(", text.replace('skill_view(name="factonio:define"', ""))
        res = measure_skill_bloat(PLUGIN_ROOT / "skills" / "define" / "SKILL.md")
        self.assertLessEqual(res["estimated_tokens"], 2850)
        self.assertLessEqual(res["chars"], 11400)

    def test_define_and_behavior_skills_keep_completion_summaries_barrier_clean(self):
        from factonio.evals.eval_skills import measure_skill_bloat
        from factonio.foundation.vocabulary import contains_holdout_reference

        retired = TestCanonicalSkillsAndGlossaryCopy.RETIRED_PROSE
        prose = TestCanonicalSkillsAndGlossaryCopy.CODE_SPAN
        neutral = ('"hidden verification scenarios"', '"prose verification scenarios"', "`[redacted]`")
        for skill, section, ref in (("define", "### 4. Complete the Card", "spec-and-modes-reference.md"),
                                    ("verify-behavior", "## Output Format", "harness-and-verdict-reference.md")):
            with self.subTest(skill=skill):
                text = self._read(f"skills/{skill}/SKILL.md")
                rule = text.split(section, 1)[1].split("\n## ", 1)[0]
                self._assert_all_in(rule, (*neutral, "`summary`", "follow-up card titles", "barrier-clean"), skill)
                guide = self._read(f"skills/{skill}/references/{ref}")
                guide = guide.split("### Barrier-clean completion summaries", 1)[1].split("\n## ", 1)[0]
                self._assert_all_in(guide, ("`[redacted]`", "`pre_tool_call`", "`kanban_complete`", "`summary`",
                                            "hidden verification scenarios", "prose verification scenarios",
                                            "reconciliation Card titles"), f"{skill} reference")
                self.assertFalse(contains_holdout_reference(prose.sub("", rule)))
                for body in (text, guide):
                    self.assertEqual(retired.findall(prose.sub("", body)), [])
                res = measure_skill_bloat(PLUGIN_ROOT / "skills" / skill / "SKILL.md")
                self.assertLessEqual(res["estimated_tokens"], 2850)
                self.assertLessEqual(res["chars"], 11400)
        self.assertIn("integer `holdout_count`", self._read("skills/define/references/spec-and-modes-reference.md"))

    def test_build_skill_ponytail_prose_follows_glossary_and_stays_out_of_other_skills(self):
        retired = TestCanonicalSkillsAndGlossaryCopy.RETIRED_PROSE
        prose = TestCanonicalSkillsAndGlossaryCopy.CODE_SPAN
        for rel in ("skills/build/SKILL.md", "skills/build/references/workflow-reference.md"):
            self.assertEqual(retired.findall(prose.sub("", self._read(rel))), [], rel)
        for path in sorted((PLUGIN_ROOT / "skills").rglob("*.md")):
            if path.relative_to(PLUGIN_ROOT / "skills").parts[0] == "build":
                continue
            text = path.read_text(encoding="utf-8")
            with self.subTest(path=str(path.relative_to(PLUGIN_ROOT))):
                self.assertNotIn("ponytail", text.lower())
                for marker in self._PONYTAIL_MARKERS:
                    self.assertNotIn(marker, text)

    def test_third_party_notices_attribute_ponytail_and_keep_pstack(self):
        notices = self._read("THIRD_PARTY_NOTICES.md")
        self.assertIn("third-party projects listed below. Their license notices", notices)
        self.assertLess(notices.index("\n## pstack\n"), notices.index("\n## ponytail\n"))
        pstack = notices.split("\n## pstack\n", 1)[1].split("\n## ", 1)[0]
        ponytail = notices.split("\n## ponytail\n", 1)[1]
        self.assertIn("https://github.com/cursor/plugins/tree/main/pstack", pstack)
        self.assertIn("Copyright (c) 2026 Lauren Tan", pstack)
        self._assert_all_in(ponytail, (
            "- Source: https://github.com/DietrichGebert/ponytail", "- Author: Dietrich Gebert", "- License: MIT",
            "`skills/build/SKILL.md`", "`skills/build/references/workflow-reference.md`", "MIT License",
            "Copyright (c) 2026 DietrichGebert",
        ), "ponytail notice")
        pstack_license, ponytail_license = (s.split("```text\n", 1)[1].split("```", 1)[0] for s in (pstack, ponytail))
        self.assertEqual(ponytail_license, pstack_license.replace("Lauren Tan", "DietrichGebert"))
        for license_text in (pstack_license, ponytail_license):
            self._assert_all_in(license_text, (
                "Permission is hereby granted, free of charge, to any person obtaining a copy",
                "The above copyright notice and this permission notice shall be included in all\n"
                "copies or substantial portions of the Software.",
                'THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND',
                "OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE\nSOFTWARE.",
            ), "MIT license block")

    def test_agents_md_rule_to_enforcer_ledger(self):
        from factonio import RETRO_BLUEPRINT_PROMPT

        header = "| Rule | Enforcer | Rung | Occurrences | Last seen |"
        # The retro blueprint reads exactly these columns.
        self.assertIn(header.strip("| "), RETRO_BLUEPRINT_PROMPT)
        # All 7 Desktop verification hooks remain required in `.factonio/harness.json`.
        hooks = {h["name"]: h for h in json.loads(self._read(".factonio/harness.json"))["hooks"]}
        for name in ("desktop-bundle-freshness", "desktop-typecheck", "desktop-lint", "desktop-arch",
                     "desktop-property-tests", "desktop-code-health", "desktop-mutation"):
            self.assertIs(hooks[name]["optional"], False, name)
        text = self._read("AGENTS.md")
        if "## Rule-to-Enforcer Ledger" not in text:
            return
        ledger = text.split("## Rule-to-Enforcer Ledger", 1)[1].split("\n## ", 1)[0]
        self.assertIn(header, ledger)
        rows = {}
        for line in ledger.splitlines():
            if not line.startswith("|"):
                continue
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cells) == 5 and cells[0] not in ("Rule", "---"):
                rows[cells[0]] = cells[1:]
        for enforcer, *_ in rows.values():
            for path in re.findall(r"`((?:tests|tools)/[\w./]+\.py|pyproject\.toml|\.github/workflows/ci\.yml)`", enforcer):
                self.assertTrue((PLUGIN_ROOT / path).is_file(), path)

    def test_design_skill_arena_judge_multi_variant_switcher(self):
        text = self._read("skills/design/SKILL.md")
        heading = "### 2b. Arena Judge Mode (Multi-Variant HTML Switcher)"
        self.assertLess(text.index("### 2. Run the Configured Design Provider"), text.index(heading))
        self.assertLess(text.index(heading), text.index("### 3. Verify Rendered Output"))
        section = text.split(heading, 1)[1].split("\n### ", 1)[0]
        self._assert_all_in(section, (
            "`role=judge`, `target=design`",
            "without `holdout/` access",
            "`<design_dir>/DESIGN.md`",
            "`## Arena Synthesis`",
            "`<design_dir>/preview.html`",
            "no external CDN",
            "Candidate A / Candidate B / ... / Synthesis",
            "`browser_exec` + `vision_analyze`",
        ), "design arena judge mode")
        self.assertNotIn("/holdout", section)
        self.assertIn("Never search for, open, or reference any `holdout/` directory", text)

    _SKILL_VIEW_REF = re.compile(r'skill_view\(name="([^"]*)", file_path="([^"]*)"\)')
    _MARKDOWN_REF = re.compile(r"\]\((references/[^)]*)\)")
    _FENCED_BLOCK = re.compile(r"^```.*?^```[^\n]*$", re.M | re.S)

    def _assert_reference_file(self, skill: str, rel: str) -> None:
        skill_dir = PLUGIN_ROOT / "skills" / skill
        self.assertRegex(rel, r"^references/[A-Za-z0-9_-]+\.md$", f"{skill}: non-canonical reference {rel!r}")
        path = skill_dir / rel
        self.assertFalse(path.parent.is_symlink() or path.is_symlink(), f"{skill}: {rel} is a symlink")
        self.assertTrue(path.is_file(), f"{skill}: {rel} does not exist")
        self.assertEqual(path.resolve(), skill_dir.resolve() / rel, f"{skill}: {rel} escapes the skill")
        self.assertGreater(path.stat().st_size, 0, f"{skill}: {rel} is empty")

    def test_all_bundled_skills_within_soft_budget_and_references_resolve(self):
        from factonio import SKILL_NAMES
        from factonio.evals.eval_skills import measure_skill_bloat

        disclosed = {"define", "design", "build", "orchestrator", "verify-behavior", "verify-code", "onboard"}
        self.assertLessEqual(disclosed, set(SKILL_NAMES))
        for skill in SKILL_NAMES:
            with self.subTest(skill=skill):
                res = measure_skill_bloat(PLUGIN_ROOT / "skills" / skill / "SKILL.md")
                self.assertEqual(res["status"], "ok", res)
                self.assertEqual(res["soft_tokens"], 3000)  # "ok" status = within the soft ceiling
                self.assertLessEqual(res["estimated_tokens"], 2850)
                self.assertLessEqual(res["chars"], 11400)
                self.assertFalse(res.get("over_budget"))
                prose = self._FENCED_BLOCK.sub("", self._read(f"skills/{skill}/SKILL.md"))
                views = self._SKILL_VIEW_REF.findall(prose)
                self.assertEqual([n for n, _ in views if n != f"factonio:{skill}"], [], f"{skill}: foreign skill_view")
                viewed = {rel for _, rel in views}
                linked = set(self._MARKDOWN_REF.findall(prose))
                for rel in sorted(viewed | linked):
                    self._assert_reference_file(skill, rel)
                if skill in disclosed:
                    self.assertTrue(viewed & linked, f"{skill} must link a reference via skill_view and markdown")

    _API_REF = "references/api-and-client-design.md"

    def test_define_api_and_client_design_reference_and_trigger(self):
        define = self._read("skills/define/SKILL.md")
        architect = define.split("### 1b. Direction and Trade-offs", 1)[1].split("\n### ", 1)[0]
        self._assert_all_in(architect, (
            "HTTP/RPC/IPC API, wire payload, or client data-fetching flow", f"[{self._API_REF}]({self._API_REF})",
            f'skill_view(name="factonio:define", file_path="{self._API_REF}")', "`### API & Client Contract`",
            "`acceptance.md` checks", "prose edge-case Holdouts",
        ), "define 1b API trigger")
        ref = self._read(f"skills/define/{self._API_REF}")
        self._assert_all_in(ref, (
            "## 1. Contract-first and evolution", "Hyrum's Law and the One-Version Rule", "open enums", "tolerant readers",
            "idempotency key", "error envelope", "unless the Workstream explicitly authorizes tightening them", "## 2. View-shaped read models (Summary vs. Detail)",
            "zero raw nested child dumps", "## 3. Pagination grain and no silent truncation", "cursor/keyset pagination",
            "truncation metadata", "## 4. Query and snapshot consistency", "one read transaction/snapshot",
            "chunked `IN (...)` queries", "recent-N window", "## 5. Client data fetching, state, and rollout skew",
            "`AbortController`", "single-flight", "`loading`, `error`, `empty`, and `content`", "non-destructive",
            "`404`/`405`", "never mask `5xx`", "## `### API & Client Contract` template for `spec.md`",
        ), "define API reference")
        self.assertIn("```markdown\n### API & Client Contract\n", ref)
        template = self._read("skills/define/references/spec-and-modes-reference.md").split(
            "## Full `spec.md` template", 1)[1]
        technical = template.split("## Technical approach", 1)[1].split("## Verification commands", 1)[0]
        self.assertIn("### API & Client Contract", technical)
        self.assertIn(f'skill_view(name="factonio:define", file_path="{self._API_REF}")', template)

    def test_code_and_behavior_checks_pair_api_and_client_sections(self):
        code = self._read("skills/verify-code/SKILL.md")
        checklist = code.split("## Review Checklist", 1)[1].split("\n## ", 1)[0]
        item15 = checklist.split("\n15. **API and client contracts (conditional):**", 1)[1]
        self._assert_all_in(item15, ("`## API and Client Contract Audit`",
                                     'skill_view(name="factonio:verify-code", file_path="references/review-reference.md")'),
                            "verify-code item 15")
        ref = self._read("skills/verify-code/references/review-reference.md")
        self.assertLess(ref.index("### Brownfield and external Repositories"), ref.index("## API and Client Contract Audit"))
        self.assertLess(ref.index("## API and Client Contract Audit"), ref.index("## Run-proven findings (long form)"))
        audit = ref.split("## API and Client Contract Audit", 1)[1].split("\n## ", 1)[0]
        self._assert_all_in(audit, (
            "`### API & Client Contract`", "**Pagination grain and silent truncation:**", "**Summary vs. detail boundaries:**",
            "internal filesystem or storage paths", "unless `spec.md`'s `### API & Client Contract` explicitly specifies them",
            "**Single-connection, single-snapshot consistency:**", "N+1",
            "recent-N window", "**Backward compatibility and rollout skew:**", "without masking `5xx`",
            "**Client races and mutation safety:**", "`AbortController`", "single-flight", "**Brownfield guardrail:**",
        ), "verify-code API audit")
        self.assertNotIn("holdout", ref.lower())
        behavior = self._read("skills/verify-behavior/SKILL.md")
        step2 = behavior.split("### 2. Run Acceptance and Holdout Scenarios", 1)[1].split("\n### ", 1)[0]
        self._assert_all_in(step2, ("**API and client flows (conditional):**", "`## API and Client Behavioral Probes`",
                                    'skill_view(name="factonio:verify-behavior", '
                                    'file_path="references/harness-and-verdict-reference.md")'), "verify-behavior 2")
        probes = self._read("skills/verify-behavior/references/harness-and-verdict-reference.md").split(
            "## API and Client Behavioral Probes", 1)[1].split("\n## ", 1)[0]
        self._assert_all_in(probes, (
            "strictly public-surface", "never read source files, `git diff`", "`>100` child rows spread across parents",
            "**Summary vs. detail:**", "internal filesystem/storage paths", "explicitly declares a bounded window size",
            "Undeclared silent truncation or dropped parents fail", "a missing store behaves as the Acceptance Contract declares",
            "unreadable or corrupt store fail closed", "transient refresh failure keeps the existing cached content",
            "for mutations that declare idempotency", "single-flight/double-submit guard survives a background refresh",
            "fire overlapping concurrent requests and confirm one in-flight effect",
            "judging sequential repeats after completion against the declared Acceptance Contract",
            "**Backward-compatible client fallback (when declared):**", "`404`/`405`",
        ), "verify-behavior API probes")

    def test_no_foreign_skill_view_in_any_skill_or_reference_file(self):
        for path in sorted((PLUGIN_ROOT / "skills").rglob("*.md")):
            skill = path.relative_to(PLUGIN_ROOT / "skills").parts[0]
            views = self._SKILL_VIEW_REF.findall(path.read_text(encoding="utf-8"))
            with self.subTest(path=str(path.relative_to(PLUGIN_ROOT))):
                self.assertEqual([n for n, _ in views if n != f"factonio:{skill}"], [])

    def test_third_party_notices_attribute_api_and_client_sources(self):
        notices = self._read("THIRD_PARTY_NOTICES.md")
        self.assertLess(notices.index("\n## pstack\n"), notices.index("\n## ponytail\n"))
        pstack_license = notices.split("\n## pstack\n", 1)[1].split("```text\n", 1)[1].split("```", 1)[0]
        for name, author, copyright_line in (
            ("addyosmani/agent-skills", "Addy Osmani", "Copyright (c) 2025 Addy Osmani"),
            ("affaan-m/ECC", "Affaan Mustafa", "Copyright (c) 2026 Affaan Mustafa"),
            ("wshobson/agents", "Seth Hobson", "Copyright (c) 2024 Seth Hobson"),
            ("vercel-labs/agent-skills", "Vercel", "Copyright (c) Vercel"),
            ("expo/skills", "650 Industries, Inc. (aka Expo)", "Copyright (c) 2025-present 650 Industries, Inc. (aka Expo)"),
        ):
            with self.subTest(name=name):
                self.assertLess(notices.index("\n## ponytail\n"), notices.index(f"\n## {name}\n"))
                section = notices.split(f"\n## {name}\n", 1)[1].split("\n## ", 1)[0]
                self._assert_all_in(section, (f"- Source: https://github.com/{name}\n", f"- Author: {author}\n",
                                              "- License: MIT\n", "- Used in:", "- Adapted patterns:"), name)
                license_text = section.split("```text\n", 1)[1].split("```", 1)[0]
                self.assertEqual(license_text, pstack_license.replace("Copyright (c) 2026 Lauren Tan", copyright_line))


# Track 4 retired spellings: Workstream Mode `kind` and the Factonio-owned Workstream `tenant`. Hermes Agent's own
# Kanban `tenant` (`HERMES_TENANT`, `create_task(..., tenant=...)`) is guarded by `test_architecture_invariants`.
TRACK4_RETIRED = re.compile(
    r"--kind\b|--tenant\b|\b(?:factonio_start|start_workstream)\([^)\n]*\bkind[ \t]*=|"
    r"\bkind[ \t]*=[ \t]*[\"']?(?:feature|bug|quick|refactor|perf|investigate|spike)\b|"
    r"\bfactonio_\w+\([^)\n]*\btenant\b|\bWORKSTREAM_KINDS\b|"
    r"\bworkstream_kind\b|\bmake_tenant\b|\bvalidate_tenant_slug\b|\bsafe_tenant_dirname\b|\bquery_tenants?_cards\b|"
    r"\bby_tenant\b|\bexclude_tenant\b|\bextra_tenant_names\b|\bTENANT_SLUG_RE\b|\bdata-tenant\b|\?tenant=|runs/<tenant>"
)
TRACK4_RETIRED_PROSE = re.compile(r"(?i:\bworkstream tenant\b|\btenant slug\b|\bworkstream kind\b)")
# A hit is legal only as documented read compatibility: a marker earlier on its line, at most 240 chars before it.
TRACK4_COMPAT_MARKER = re.compile(r"(?i)historical|retired|legacy|pre-rename")


def track4_retired_hits(text: str, patterns: tuple[re.Pattern[str], ...] = (TRACK4_RETIRED, TRACK4_RETIRED_PROSE),
                        exempt_span: re.Pattern[str] | None = None) -> list[str]:
    """``"<line>: <spelling>"`` for every retired spelling outside documented read-compatibility context.

    ``exempt_span`` matches are blanked (same length, newlines kept) before scanning, so only those exact
    spans are exempt and the rest of their line is still checked.
    """
    if exempt_span is not None:
        text = exempt_span.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), text)
    hits = []
    for pattern in patterns:
        for m in pattern.finditer(text):
            start = text.rfind("\n", 0, m.start()) + 1
            if not TRACK4_COMPAT_MARKER.search(text, max(start, m.start() - 240), m.start()):
                hits.append(f"{text.count(chr(10), 0, m.start()) + 1}: {m.group(0)}")
    return hits


class TestCanonicalSkillsAndGlossaryCopy(unittest.TestCase):
    """Bundled skills, worker SOUL and prompts use GLOSSARY.md names; retired skill dirs stay gone."""

    CANONICAL = ("orchestrator", "define", "design", "build", "verify-code", "verify-behavior", "verify-formal", "verify-specialist", "onboard")
    RETIRED_SKILLS = ("implement", "verify-diff", "verify-blackbox")
    # Retired prose outside code spans, in any casing (headings included); wire values such as
    # `[verify:blackbox]`, `--repo` or `owner/repo` stay legal in backticks and fenced blocks.
    RETIRED_PROSE = re.compile(
        r"(?i:black-?box|diff check|diff verification|fix[- ]rounds?|work units?|verify panel)|"
        r"(?i:\bphase 3[ab]\b|deterministic gate|automated checks|\blayer[- ][ab]\b)|"
        r"\bImplementation\b|\bDefinition\b|\b[Rr]epo(?:s|'s)?\b"
    )
    CODE_SPAN = re.compile(r"```.*?```|`[^`\n]*`", re.DOTALL)

    def _prose(self, text: str) -> str:
        return self.CODE_SPAN.sub("", text)

    def test_retired_prose_guard_catches_every_casing(self):
        for retired in ("Attack the Premise (Fix-Round Circuit Breaker)", "## Worked Example (Repo-Agnostic)",
                        "## Repo design system", "the repo's tokens", "per-repo override", "Strictly black-box",
                        "read the Work Unit", "a Blackbox pass", "Fix Rounds left", "Diff Check",
                        "## Layer B Only When Phase 3a Receipt Present", "the phase 3b cards", "Deterministic Gate",
                        "while Automated Checks run", "Layer A always runs", "a Layer-B skip"):
            with self.subTest(retired=retired):
                self.assertTrue(self.RETIRED_PROSE.search(self._prose(retired)), retired)
        for canonical in ("Attack the Premise (Retry Circuit Breaker)", "## Worked Example (Repository-Agnostic)",
                          "per-Repository override", "`--repo <owner/repo>`", "`[verify:blackbox]`",
                          "a single-implementation interface", "Mechanical Verification", "Exploratory Checks",
                          "`deterministic_verify`", "`Automated checks`", "Layer 2", "Phase 1b Design"):
            with self.subTest(canonical=canonical):
                self.assertIsNone(self.RETIRED_PROSE.search(self._prose(canonical)), canonical)

    def test_skill_dirs_and_frontmatter_names_are_canonical(self):
        from factonio import SKILL_NAMES

        self.assertEqual(SKILL_NAMES, self.CANONICAL)
        on_disk = sorted(p.parent.name for p in (PLUGIN_ROOT / "skills").glob("*/SKILL.md"))
        self.assertEqual(on_disk, sorted(self.CANONICAL))
        for retired in self.RETIRED_SKILLS:
            self.assertFalse((PLUGIN_ROOT / "skills" / retired).exists(), retired)
        for skill in self.CANONICAL:
            head = (PLUGIN_ROOT / "skills" / skill / "SKILL.md").read_text(encoding="utf-8").split("---", 2)[1]
            self.assertIn(f"\nname: {skill}\n", head)

    def test_skills_and_references_use_glossary_terms(self):
        retired_refs = ("factonio:implement", "factonio:verify-diff", "factonio:verify-blackbox",
                        "skills/implement/", "skills/verify-diff/", "skills/verify-blackbox/")
        for path in sorted((PLUGIN_ROOT / "skills").rglob("*.md")):
            with self.subTest(path=str(path.relative_to(PLUGIN_ROOT))):
                text = path.read_text(encoding="utf-8")
                for ref in retired_refs:
                    self.assertNotIn(ref, text)
                self.assertEqual(self.RETIRED_PROSE.findall(self._prose(text)), [])
        for skill, ref in (("build", "workflow-reference.md"), ("verify-code", "review-reference.md"),
                           ("verify-behavior", "harness-and-verdict-reference.md")):
            text = (PLUGIN_ROOT / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn(f'skill_view(name="factonio:{skill}", file_path="references/{ref}")', text)

    def test_orchestrator_and_arena_only_reference_registered_skills(self):
        registered = {f"factonio:{name}" for name in self.CANONICAL}
        for pkg in ("orchestrator", "arena/arena"):
            package = sorted((PLUGIN_ROOT / "src/factonio" / pkg).glob("*.py"))
            self.assertTrue(package, f"expected the {pkg}/ package")
            package_found: set[str] = set()
            for path in package:
                found = set(re.findall(r"factonio:[a-z][a-z0-9-]*", path.read_text(encoding="utf-8")))
                package_found |= found
                with self.subTest(file=path.relative_to(PLUGIN_ROOT).as_posix()):
                    self.assertEqual(sorted(found - registered), [])
            self.assertTrue(package_found, f"expected at least one factonio:<skill> reference in {pkg}/")

    def test_orchestrator_prompt_uses_glossary_terms_and_keeps_tool_names(self):
        import factonio

        prompt = factonio.ORCHESTRATOR_PROMPT_SECTION
        for term in ("Define", "Design", "Build", "Verify", "Code Check", "Behavior Check", "Merge Gate",
                     "Decision Trail", "Retry", "Repository", "Workstream", "Unit"):
            self.assertIn(term, prompt)
        for tool in ("factonio_add_repo", "factonio_update_repo", "factonio_start", "factonio_spawn_design",
                     "factonio_spawn_build", "factonio_spawn_verify", "factonio_change_gate", "factonio_land_change",
                     "factonio_publish_change", "factonio_restack_change", "factonio_evaluate_panel", "factonio_spawn_arena",
                     "factonio_evaluate_arena", "factonio_bootstrap_verify", "factonio_triage_issues",
                     "factonio_log_decision"):
            self.assertIn(tool, prompt)
        self.assertEqual(self.RETIRED_PROSE.findall(self._prose(prompt)), [])

    def test_blueprints_and_worker_soul_use_glossary_terms(self):
        import factonio
        from factonio.setup.profile_setup import WORKER_SOUL_MD

        for name in ("RETRO_BLUEPRINT_PROMPT", "HARNESS_AUDIT_BLUEPRINT_PROMPT", "ISSUE_INTAKE_BLUEPRINT_PROMPT"):
            text = self._prose(getattr(factonio, name))
            with self.subTest(prompt=name):
                self.assertEqual(self.RETIRED_PROSE.findall(text), [])
                self.assertNotRegex(text, r"\brepo\b|\bworkstream\b|decision trail|\[implement\]")
        soul = self._prose(WORKER_SOUL_MD)
        self.assertEqual(self.RETIRED_PROSE.findall(soul), [])
        for term in ("Build Cards", "Code Check Cards", "Behavior Check Cards", "Information Barrier", "Worktree",
                     "Acceptance Contract", "Holdouts"):
            self.assertIn(term, soul)

    LINK_TARGET = re.compile(r"\]\([^)\s]*\)")

    def _repo_docs(self) -> dict[str, str]:
        rels = ["README.md", "AGENTS.md", "CONTRIBUTING.md", "SECURITY.md",
                ".github/pull_request_template.md"]
        rels += [p.relative_to(PLUGIN_ROOT).as_posix() for p in sorted((PLUGIN_ROOT / "docs").rglob("*.md"))]
        return {rel: (PLUGIN_ROOT / rel).read_text(encoding="utf-8")
                for rel in rels if (PLUGIN_ROOT / rel).is_file()}

    def test_repo_docs_use_glossary_terms_and_canonical_skill_paths(self):
        docs = self._repo_docs()
        self.assertIn("README.md", docs)
        self.assertIn("AGENTS.md", docs)
        self.assertIn(".github/pull_request_template.md", docs)
        self.assertTrue(set(TOPIC_GUIDES) <= set(docs))
        for rel, text in docs.items():
            with self.subTest(doc=rel):
                # Link targets such as `pr-gate-and-repos.md` are file names, not prose.
                prose = self.LINK_TARGET.sub("]()", self._prose(text))
                self.assertEqual(self.RETIRED_PROSE.findall(prose), [])
                for retired in ("skills/implement/", "skills/verify-diff/", "skills/verify-blackbox/"):
                    self.assertNotIn(retired, text)
        corpus = readme_and_guides()
        for path in ("skills/build/", "skills/verify-code/", "skills/verify-behavior/"):
            with self.subTest(doc="README.md + guides", path=path):
                self.assertIn(path, corpus)

    def test_prompts_manifest_skills_and_docs_use_canonical_change_names(self):
        """Skills and live docs are scanned by `tools/check_repo_integrity.py` (repo-integrity hook); the prompts,
        worker SOUL and manifest Factonio injects at runtime reuse the same retired `*_pr` name guard."""
        import factonio
        from factonio.setup.profile_setup import WORKER_SOUL_MD

        sys.path.insert(0, str(PLUGIN_ROOT / "tools"))
        try:
            import check_repo_integrity as integrity
        finally:
            sys.path.pop(0)
        texts = {"plugin.yaml": (PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8"), "WORKER_SOUL_MD": WORKER_SOUL_MD}
        for name in ("ORCHESTRATOR_PROMPT_SECTION", "RETRO_BLUEPRINT_PROMPT", "HARNESS_AUDIT_BLUEPRINT_PROMPT",
                     "ISSUE_INTAKE_BLUEPRINT_PROMPT"):
            texts[name] = getattr(factonio, name)
        from factonio.evals.eval_skills import _SKILL_CONTRACTS

        # Skill contract phrases are pinned prose too: none may require a retired name.
        texts.update({f"{skill}:{cid}": "\n".join(phrases)
                      for skill, checks in _SKILL_CONTRACTS.items() for cid, _desc, phrases in checks})
        for rel, text in texts.items():
            with self.subTest(text=rel):
                self.assertEqual(integrity.retired_change_name_hits(text), [])
        errors: list[str] = []
        integrity.check_retired_change_names(errors)
        self.assertEqual(errors, [])
        scanned = {p.relative_to(PLUGIN_ROOT).as_posix() for p in (PLUGIN_ROOT / "skills").rglob("*.md")}
        self.assertTrue({f"skills/{skill}/SKILL.md" for skill in self.CANONICAL} <= scanned)
        self.assertTrue({"README.md", "SECURITY.md", "docs/THREAT_MODEL.md", "AGENTS.md"} <= set(integrity.CHANGE_NAME_DOCS))

    def test_repo_docs_document_canonical_contracts_and_historical_read_compat(self):
        docs = self._repo_docs()
        targets: list[tuple[str, str, tuple[str, ...]]] = [("README.md + guides", readme_and_guides(), (
            "--max-retries N", "`max_retries`", "`default_max_retries`", "`factonio_add_repo`", "`factonio_update_repo`",
            "`PATCH /repos/{slug}`", "hermes factonio models [--repo SLUG] [--phase P]", "--phase build",
            "`factonio:build`", "`factonio:verify-code`", "`factonio:verify-behavior`",
            "`[build]`", "`[verify:code]`", "`[verify:behavior]`", "`factonio_build`", "`factonio_spawn_build`",
            "`verify_code_task_id` / `verify_behavior_task_id` / `code_model` / `behavior_model`",
            "historical `trail.db` rows", "Historical read compatibility (read-only)", "`default_max_fix_rounds`", "`factonio_implement`",
        ))]
        arch = "\n".join(docs[rel] for rel in docs if rel.startswith("docs/architecture/"))
        if arch:
            targets.append(("docs/architecture/", arch, (
                "`validators.validate_retry_limit`", "`max_retries`", "`default_max_retries`", "`default_max_fix_rounds`",
                "`verify_code_task_id`", "`verify_behavior_task_id`", "`phase=\"build\"`", "`normalizeWirePhase`",
                "`spawn_build_card`", "`retry_cap_reached`", "`avg_runs_per_build_card`",
            )))
        for label, text, needles in targets:
            for needle in needles:
                with self.subTest(doc=label, needle=needle):
                    self.assertIn(needle, text)
        retired = ("resolve_retry_limit_pair", "factonio_spawn_implement", "spawn_implementation_card",
                   "resolve_default_max_fix_rounds", "fix_cap_reached",
                   "[--max-fix-rounds N]", "alias of `--max-fix-rounds`", "persisted as `max_fix_rounds`")
        skills = {str(p.relative_to(PLUGIN_ROOT)): p.read_text(encoding="utf-8") for p in (PLUGIN_ROOT / "skills").rglob("*.md")}
        for rel, text in {**docs, **skills}.items():
            stale = retired + (('"implement"', '"verify-diff"', '"verify-blackbox"') if rel in skills else ())
            for phrase in stale:
                with self.subTest(doc=rel, retired=phrase):
                    self.assertNotIn(phrase, text)

    def test_track4_guard_catches_retired_spellings_and_allows_documented_compat(self):
        for retired in ("hermes factonio start <repo> <request> --kind bug", "`trail --audit --tenant <t>`",
                        'factonio_start(repo="a/b", request="x", kind="bug")', "factonio_spawn_verify(repo, tenant, pr)",
                        'factonio_evaluate_arena(tenant="ws")', "`WORKSTREAM_KINDS`", "`card.workstream_kind`",
                        "`make_tenant`", "`validate_tenant_slug`", "`safe_tenant_dirname`", "`query_tenant_cards`",
                        "`query_tenants_cards`", "`summary.by_tenant`", "`exclude_tenant=`", "`extra_tenant_names`",
                        "`TENANT_SLUG_RE`", 'data-tenant="ws"', "GET /trail?tenant=ws", "`runs/<tenant>/repro/`",
                        "- Workstream tenant: `ws`", "must be a tenant slug", "the Workstream Kind",
                        '**Bug (`kind="bug"`):**', "kind='investigate'", 'factonio_start(repo="a/b", kind = "bug")',
                        'start_workstream(kind="bug")', "factonio_start(repo, kind\t=mode)", "kind = 'perf'",
                        "kind=feature", "kind=bug", "kind = refactor", "kind=quick", "kind=investigate", "kind=spike",
                        "factonio_start · repo=acme/payments-api · kind=feature · issue=#42"):
            with self.subTest(retired=retired):
                self.assertEqual(len(track4_retired_hits(retired)), 1, retired)
        for allowed in ("hermes factonio start <repo> <request> --mode bug", "`trail --audit --workstream <w>`",
                        'factonio_start(repo="a/b", mode="bug")', 'kanban_block(kind="needs_input")',
                        'start_workstream(mode = "bug")', 'kanban_block(kind = "needs_input")',
                        "`workstream_mode`", "`by_workstream`", "`runs/<workstream>/repro/`", "`_WORKSTREAM_KINDS`",
                        "a historical `?tenant=` link still resolves", "the retired `--tenant` flag exits 2",
                        "legacy `workstream_kind` / `by_tenant` fields", "`kanban_list(tenant=...)`",
                        "kanban_block(kind=needs_input)", "kind=feature_flag", "subkind=bug",
                        "the retired kind=bug spelling",
                        "factonio_start · repo=acme/payments-api · mode=feature · issue=#42"):
            with self.subTest(allowed=allowed):
                self.assertEqual(track4_retired_hits(allowed), [], allowed)
        far = "historical " + "x" * 250 + " `--tenant`"
        self.assertEqual(len(track4_retired_hits(far)), 1)
        self.assertEqual(len(track4_retired_hits("historical\n`--tenant`")), 1)

    def test_skills_docs_and_prompts_have_no_track4_retired_spellings(self):
        import factonio
        from factonio.evals.eval_skills import score_skill_contract
        from factonio.setup.profile_setup import WORKER_SOUL_MD

        surfaces = dict(self._repo_docs())
        for rel in ("GLOSSARY.md", "THIRD_PARTY_NOTICES.md", ".factonio/verify.md"):
            path = PLUGIN_ROOT / rel
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8")
            surfaces[rel] = "\n".join(line for line in text.splitlines() if not line.startswith("_Avoid_:"))
        surfaces.update({str(p.relative_to(PLUGIN_ROOT)): p.read_text(encoding="utf-8")
                         for p in sorted((PLUGIN_ROOT / "skills").rglob("*.md"))})
        for name in ("ORCHESTRATOR_PROMPT_SECTION", "RETRO_BLUEPRINT_PROMPT", "HARNESS_AUDIT_BLUEPRINT_PROMPT",
                     "ISSUE_INTAKE_BLUEPRINT_PROMPT"):
            surfaces[name] = getattr(factonio, name)
        surfaces["WORKER_SOUL_MD"] = WORKER_SOUL_MD
        surfaces["skill contracts"] = json.dumps([c["missing"] for skill in factonio.SKILL_NAMES
                                                  for c in score_skill_contract(skill, "")["checks"]])
        self.assertGreaterEqual(len(surfaces), 24)
        for rel, text in surfaces.items():
            with self.subTest(surface=rel):
                self.assertEqual(track4_retired_hits(text), [])
        prompt = factonio.ORCHESTRATOR_PROMPT_SECTION
        self.assertLess(len(prompt), 2900)
        self.assertNotRegex(prompt, r"\btenant\b|\bkind\b")
        self.assertIn('mode="bug", issue_number=N)', factonio.ISSUE_INTAKE_BLUEPRINT_PROMPT)


class TestMarketplaceCatalogReadiness(unittest.TestCase):
    """Marketplace catalog contract: manifest floor, public hermes_yaml imports, and README parity."""

    @staticmethod
    def _read(rel: str) -> str:
        return (PLUGIN_ROOT / rel).read_text(encoding="utf-8")

    def _manifest(self) -> dict:
        from hermes_yaml import safe_load

        data = safe_load(self._read("plugin.yaml"))
        self.assertIsInstance(data, dict)
        return data

    def test_manifest_requires_hermes_floor_and_design_provider_schema(self):
        from factonio.foundation.vocabulary import DESIGN_PROVIDERS, LEGACY_DESIGN_PROVIDERS

        manifest = self._manifest()
        self.assertEqual(manifest["requires_hermes"], ">=0.23.0")
        schema = manifest["config_schema"]["design_provider"]
        self.assertEqual(schema["default"], "hermes")
        self.assertEqual(schema["choices"], ["hermes", "claude-design", "off"])
        self.assertEqual(DESIGN_PROVIDERS, ("hermes", "claude-design", "off"))
        self.assertEqual(LEGACY_DESIGN_PROVIDERS, ("auto",))

    def test_production_code_imports_only_public_hermes_yaml_names(self):
        import ast

        for rel in ("src/factonio/__init__.py", *sorted(PLUGIN_ROOT.glob("src/factonio/config/config/*.py")), "src/factonio/setup/profile_setup.py"):
            tree = ast.parse(self._read(rel))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    self.assertNotIn("hermes_yaml", [a.name for a in node.names], rel)
                elif isinstance(node, ast.ImportFrom) and node.module == "hermes_yaml":
                    names = {a.name for a in node.names}
                    self.assertLessEqual(names, {"safe_load", "safe_dump"}, rel)

    def test_readme_documents_every_cli_subcommand_and_agent_tool(self):
        from factonio.entrypoints.commands import COMMAND_SPECS

        readme = readme_and_guides()
        self.assertEqual(len(COMMAND_SPECS), 29)
        for spec in COMMAND_SPECS:
            self.assertRegex(readme, rf"`hermes factonio {re.escape(spec.name)}[ `\\|]", spec.name)
        tools = self._manifest()["provides_tools"]
        self.assertEqual(len(tools), 19)
        for tool in tools:
            self.assertIn(f"- `{tool}` —", readme, tool)
        self.assertIn(f"all {len(tools)} agent tool names (including `factonio_spawn_build`) and all {len(COMMAND_SPECS)} CLI subcommands", readme)

    def test_cli_guide_rows_list_every_live_flag_and_positional_choice(self):
        import argparse

        from factonio.entrypoints.commands import COMMAND_SPECS

        lines = self._read("docs/cli-and-tools.md").splitlines()
        for spec in COMMAND_SPECS:
            rows = [ln for ln in lines if re.match(rf"\| `hermes factonio {re.escape(spec.name)}[ `\\]", ln)]
            self.assertEqual(len(rows), 1, spec.name)
            synopsis = rows[0].split("` | ", 1)[0]
            parser = spec.register_parser(argparse.ArgumentParser().add_subparsers())
            needles = {"--json"}
            for action in parser._actions:
                needles |= {o for o in action.option_strings if o.startswith("--") and o != "--help"}
                if not action.option_strings and action.choices:
                    needles |= set(action.choices)
            for needle in sorted(needles):
                with self.subTest(command=spec.name, needle=needle):
                    self.assertRegex(synopsis, rf"(?<![\w-]){re.escape(needle)}(?![\w-])")

    def test_cli_guide_documents_every_dashboard_route_and_bundled_skill(self):
        sys.path.insert(0, str(PLUGIN_ROOT / "tools"))
        try:
            import check_repo_integrity as integrity
        finally:
            sys.path.pop(0)
        guide = self._read("docs/cli-and-tools.md")
        routes = re.findall(r'@router\.(get|post|patch|put|delete)\("([^"]+)"', self._read("dashboard/plugin_api.py"))
        self.assertEqual(len(routes), 42)
        for verb, path in routes:
            self.assertIn(f"`{verb.upper()} /api/plugins/factonio{path}`", guide)
        self.assertEqual(len(integrity.EXPECTED_SKILLS), 9)
        for skill in integrity.EXPECTED_SKILLS:
            self.assertIn(f"`factonio:{skill}`", guide)

    def test_topic_guides_link_readme_and_each_other(self):
        self.assertIn("](docs/cli-and-tools.md)", readme_and_guides())
        for rel in TOPIC_GUIDES:
            guide = self._read(rel)
            self.assertTrue(guide.startswith("# "), rel)
            for other in TOPIC_GUIDES:
                if other != rel:
                    with self.subTest(guide=rel, link=other):
                        self.assertIn(f"]({other.removeprefix('docs/')})", guide)

    def test_readme_is_marketplace_markdown_with_disclosures(self):
        readme = self._read("README.md")
        self.assertLessEqual(len(readme.encode("utf-8")), 10000)
        for doc in ("docs/ARCHITECTURE.md", "SECURITY.md", "docs/THREAT_MODEL.md", "AGENTS.md"):
            self.assertIn(f"]({doc})", readme)
        banner, rest = readme.split("</picture>\n</p>\n", 1)
        self.assertIn("<picture>", banner)
        for tag in ("<details", "<summary", '<p align="center">', "<br>", "<sub>"):
            self.assertNotIn(tag, rest)
        self.assertNotIn("90 clean-room tests", readme)
        self.assertIn("hermes plugins install https://github.com/omnim-ai/factonio\n", readme)
        headings = re.findall(r"^## (.+)$", readme, flags=re.M)
        sec = "Security, permissions, and local storage"
        self.assertLess(headings.index(sec), headings.index("Developing and contributing"))
        self.assertEqual(
            headings[headings.index("Affiliation and trademarks") - 2:headings.index("Affiliation and trademarks")],
            ["Acknowledgments", "Setting this up for your team"],
        )
        body = readme.split(f"## {sec}", 1)[1].split("\n## ", 1)[0]
        for phrase in ("`git`", "`gh`", "`claude`", "`approvals.mode: off`", "`hermes factonio init`",
                       "--apply-config", "<HERMES_HOME>/plugin-data/factonio/", "repos.json", "runs/", "trail.db"):
            self.assertIn(phrase, body)


_WIN32_PROBE = r"""
import argparse, contextlib, importlib.util, io, json, logging, os, pathlib, shutil, sys
root = sys.argv[1]
sys.modules["fcntl"] = None
os.name, sys.platform = sys.argv[2], "win32"
logs = []
handler = logging.Handler(); handler.emit = lambda r: logs.append([r.name, r.levelname, r.getMessage()])
logging.getLogger("factonio").addHandler(handler)
spec = importlib.util.spec_from_file_location("_fp", os.path.join(root, "__init__.py"), submodule_search_locations=[root])
pkg = importlib.util.module_from_spec(spec); sys.modules["_fp"] = pkg; spec.loader.exec_module(pkg)
calls = []
class Ctx:
    def register_cli_command(self, *a, **k): calls.append((a, k))
    def __getattr__(self, name): raise AssertionError(name)
pkg.register(Ctx())
(name,), kw = calls[0]
runs = []
for argv in json.loads(sys.argv[3]):
    parser = argparse.ArgumentParser(prog="hermes")
    sp = parser.add_subparsers(dest="command").add_parser(name, help=kw["help"], description=kw["description"])
    kw["setup_fn"](sp)
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            kw["handler_fn"](parser.parse_args(argv)); code = None
        except SystemExit as exc:
            code = exc.code
    runs.append([argv, code, out.getvalue(), err.getvalue()])
print(json.dumps({"msg": sys.modules["_fp.src.factonio"].UNSUPPORTED_PLATFORM_ERROR, "calls": len(calls), "kw": sorted(kw),
                  "help": [kw["help"], kw["description"]], "logs": logs, "runs": runs,
                  "heavy": sorted(m for m in sys.modules if m.startswith("_fp.src.factonio.") and "foundation" not in m)}))
"""


class TestUnsupportedPlatform(unittest.TestCase):
    TEXT_ARGVS = (["factonio"], ["factonio", "doctor"], ["factonio", "init"], ["factonio", "setup"],
                  ["factonio", "status", "--all"], ["factonio", "harness", "check", ".", "--run-doctor", "--run-hooks"])
    JSON_ARGVS = (["factonio", "--json", "doctor"], ["factonio", "doctor", "--json"],
                  ["factonio", "harness", "check", ".", "--run-hooks", "--json"])

    def test_simulated_native_windows_loads_degraded_cli_only(self):
        import subprocess

        argvs = [*self.TEXT_ARGVS, *self.JSON_ARGVS, ["factonio", "--help"]]
        for os_name in ("nt", "posix"):
            with self.subTest(os_name=os_name):
                proc = subprocess.run([sys.executable, "-c", _WIN32_PROBE, str(PLUGIN_ROOT), os_name, json.dumps(argvs)],
                                      capture_output=True, text=True, timeout=60, check=False)
                self.assertEqual((proc.returncode, proc.stderr), (0, ""))
                res = json.loads(proc.stdout)
                msg = res["msg"]
                self.assertIn(f"os.name={os_name!r}, sys.platform='win32'", msg)
                self.assertEqual((res["calls"], res["kw"], res["help"], res["heavy"]),
                                 (1, ["description", "handler_fn", "help", "setup_fn"], [msg, msg], []))
                self.assertEqual(res["logs"], [["factonio", "ERROR", msg]])
                runs = {tuple(argv): (code, out, err) for argv, code, out, err in res["runs"]}
                for argv in self.TEXT_ARGVS:
                    self.assertEqual(runs[tuple(argv)], (1, "", f"Error: {msg}\n"), argv)
                for argv in self.JSON_ARGVS:
                    code, out, err = runs[tuple(argv)]
                    self.assertEqual((code, json.loads(out), err), (1, {"ok": False, "error": msg}, ""), argv)
                code, out, _ = runs[("factonio", "--help")]
                self.assertEqual(code, 0)
                self.assertIn(msg, " ".join(out.split()))

    def test_degraded_registration_in_process(self):
        import argparse, factonio, io
        from contextlib import redirect_stderr, redirect_stdout
        ctx, msg, body = mock.Mock(spec=["register_cli_command"]), "unsupported host", '{\n  "ok": false,\n  "error": "unsupported host"\n}\n'
        with mock.patch.object(factonio, "UNSUPPORTED_PLATFORM_ERROR", msg), self.assertLogs("factonio", "ERROR") as logs:
            factonio.register(ctx)
        (name,), kw = ctx.register_cli_command.call_args
        self.assertEqual((logs.output, name, kw["help"], kw["description"]), ([f"ERROR:factonio:{msg}"], "factonio", msg, msg))
        parser = argparse.ArgumentParser()
        kw["setup_fn"](parser)
        for argv, want in ((["doctor"], ("", f"Error: {msg}\n")), (["--json", "x"], (body, "")), (["x", "--json"], (body, ""))):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err), self.assertRaises(SystemExit) as stop:
                kw["handler_fn"](parser.parse_args(argv))
            self.assertEqual((stop.exception.code, out.getvalue(), err.getvalue()), (1, *want), argv)

    def test_posix_host_is_supported_and_docs_state_the_os_matrix(self):
        import factonio

        self.assertIsNone(factonio.UNSUPPORTED_PLATFORM_ERROR)
        for rel in ("README.md", "docs/configuration.md"):
            text = (PLUGIN_ROOT / rel).read_text(encoding="utf-8")
            for phrase in ("WSL2", "/mnt/c/", "Native Windows", "macOS"):
                self.assertIn(phrase, text, rel)


if __name__ == "__main__":
    unittest.main()
