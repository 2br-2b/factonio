"""Clean-room tests for dedicated `factonio` profile setup and phase model resolution."""

from __future__ import annotations

import contextlib
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Iterator, Optional
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home, profile_free_temp_root

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

# The owner's outcome-first invariant (docs/PRODUCT.md "Outcomes over methods") and its worker SOUL form.
PRODUCT_INVARIANT = (
    "The factory owns guarantees. Agents choose methods. The Repository owns its conventions. The owner makes decisions.",
    "A mandated method is justified only when it protects a named guarantee.",
    "1. Would an equally valid alternative pass?",
    "2. Would following every step while missing the outcome fail?",
    "3. What does each mandated method protect?",
    "After a failure, prefer stronger acceptance evidence plus a regression example over a new universal instruction.",
)
SOUL_INVARIANT = (
    "its binding outcomes and constraints, not a checklist of steps",
    "The method is your choice unless it protects a named guarantee",
    "Repository conventions govern",
)
STEP_MANDATE = re.compile(r"(?i)\bfollow (?:every|each|all(?: the)?) steps?\b")


def outcome_first_problems(text: str, required: tuple[str, ...]) -> list[str]:
    """Why ``text`` fails the outcome-first invariant: a missing statement or a "follow every step" reversal."""
    return [f"missing: {line}" for line in required if line not in text] + STEP_MANDATE.findall(text)


class TestProfileAndModels(unittest.TestCase):
    def test_init_profile_idempotent_and_doctor_passes_profile_checks(self):
        import hermes_yaml as yaml
        from factonio.setup.profile_setup import init_factonio_profile, run_doctor

        with isolated_hermes_home() as home:
            (home / "config.yaml").write_text(
                "model:\n  provider: openai-codex\n  default: gpt-5.3-codex\n",
                encoding="utf-8",
            )

            first = init_factonio_profile(PLUGIN_ROOT, apply_root_config=True, max_concurrent_workers=4)
            self.assertTrue(first["ok"])
            self.assertTrue(first["created"])
            self.assertTrue(first["soul_written"])
            self.assertEqual(first["plugin_link"]["action"], "linked")

            # Verify worker config
            wcfg = yaml.safe_load((home / "profiles" / "factonio" / "config.yaml").read_text())
            self.assertEqual(wcfg["approvals"]["mode"], "off")
            self.assertIn("factonio", wcfg["plugins"]["enabled"])
            self.assertEqual(wcfg["kanban"]["max_in_progress_per_profile"], 4)

            # Verify root config updates applied
            rcfg = yaml.safe_load((home / "config.yaml").read_text())
            self.assertIs(rcfg["kanban"]["dispatch_in_gateway"], True)
            self.assertIs(rcfg["kanban"]["auto_decompose"], False)
            self.assertEqual(rcfg["kanban"]["max_in_progress"], 4)

            # Atomic owner-only writes under the settings lock: 0o600, a sibling lockfile, no leftover temp file
            for cfg in (home / "profiles" / "factonio" / "config.yaml", home / "config.yaml"):
                self.assertEqual(cfg.stat().st_mode & 0o777, 0o600, cfg)
                self.assertTrue(cfg.with_name("config.yaml.lock").exists(), cfg)
                self.assertEqual([p.name for p in cfg.parent.glob(".config.yaml.*.tmp")], [])

            # Second call is idempotent
            second = init_factonio_profile(PLUGIN_ROOT, apply_root_config=True)
            self.assertFalse(second["created"])
            self.assertFalse(second["soul_written"])
            self.assertEqual(second["plugin_link"]["action"], "unchanged")

            # Doctor checks on worker profile all pass
            doc = run_doctor(PLUGIN_ROOT)
            by_name = {c["name"]: c for c in doc["checks"]}
            for key in ("worker_profile", "worker_plugin_link", "worker_plugin_enabled", "worker_approvals_off"):
                self.assertTrue(by_name[key]["ok"], f"Check {key} failed: {by_name[key]}")

    def test_doctor_warns_on_legacy_auto_design_provider(self):
        from unittest import mock

        from factonio.config.config import save_settings
        from factonio.setup.profile_setup import run_doctor

        with isolated_hermes_home():
            with mock.patch("factonio.config.config.detect_claude_design_support") as probe:
                default = run_doctor(PLUGIN_ROOT)
                save_settings({"design_provider": "auto"})
                legacy = run_doctor(PLUGIN_ROOT)
            probe.assert_not_called()
        self.assertEqual(default["design"]["effective"], "hermes")
        self.assertFalse([w for w in default["warnings"] if "design_provider" in w])
        self.assertNotIn("claude_design", {c["name"] for c in legacy["checks"]})
        deprecations = [w for w in legacy["warnings"] if "design_provider=auto" in w]
        self.assertEqual(len(deprecations), 1)
        self.assertIn("deprecated", deprecations[0])
        self.assertIn("`hermes`", deprecations[0])
        self.assertIn("`claude-design`", deprecations[0])
        self.assertEqual(legacy["design"]["effective"], "hermes")

    def test_doctor_fails_closed_on_claude_design_without_claude_cli(self):
        from unittest import mock

        from factonio.config.config import save_settings
        from factonio.setup.profile_setup import run_doctor

        with isolated_hermes_home():
            save_settings({"design_provider": "claude-design"})
            with mock.patch("factonio.config.config.detect_claude_design_support",
                            return_value={"claude_bin": None, "available": False}):
                doc = run_doctor(PLUGIN_ROOT)
        check = {c["name"]: c for c in doc["checks"]}["claude_design"]
        self.assertFalse(check["ok"])
        self.assertFalse(doc["ok"])
        self.assertIn("`claude` CLI on PATH", check["detail"])
        self.assertNotIn("credentials", check["detail"])

    def test_worker_soul_execution_contract_preserves_information_barriers(self):
        from factonio.setup.profile_setup import WORKER_SOUL_MD, init_factonio_profile

        with isolated_hermes_home() as home:
            init_factonio_profile(PLUGIN_ROOT)
            soul = (home / "profiles" / "factonio" / "SOUL.md").read_text(encoding="utf-8")
        self.assertEqual(soul, WORKER_SOUL_MD)

        # The original five rules stay intact and in order.
        for rule in (
            "1. Start every Card by following the preloaded `factonio:*` skill instructions for your Phase.",
            "2. Stay strictly within the scope and Information Barrier of your Card:",
            "3. Verify claims with real commands and test output before completing a Card.",
            "4. Keep comments and completion summaries concise and structured.",
            "5. Never invent secrets, never bypass CI gates,",
        ):
            self.assertIn(rule, soul)

        # Information barriers per phase are unchanged.
        self.assertIn("Design Cards read the Specification (`spec.md`) and the Repository; never look for or read `holdout/` Holdouts.", soul)
        self.assertIn("Build Cards read the Specification (`spec.md`), approved `design/` artifacts (if linked), and code; never look for or read `holdout/` Holdouts.", soul)
        self.assertIn("Code Check Cards read the Specification (`spec.md`), approved `design/` artifacts (if linked), and the PR diff; never read `holdout/`.", soul)
        self.assertIn("never read `git diff` or source files.", soul)

        # New execution contract adapted from pstack's worker.md.
        self.assertIn("## Execution Contract", soul)
        self.assertIn("acceptance bar is the whole bar", soul)
        self.assertIn("reversible Build choices", soul)
        self.assertIn("record the rationale", soul)
        self.assertIn("product decisions, missing access, or irreversible risk", soul)
        self.assertIn("pre-existing base defects", soul)
        self.assertIn("newly reaches or copies", soul)
        self.assertLess(soul.index("5. Never invent secrets"), soul.index("## Execution Contract"))

    def test_fresh_init_soul_and_product_carry_outcome_first_invariant(self):
        from factonio.setup.profile_setup import WORKER_SOUL_MD, init_factonio_profile

        with isolated_hermes_home(profile_free_temp_root()) as home:
            self.assertNotIn("profiles", home.resolve().parts)
            result = init_factonio_profile(PLUGIN_ROOT)
            soul_path = home / "profiles" / "factonio" / "SOUL.md"
            self.assertEqual(Path(result["profile_dir"]).resolve(), soul_path.parent.resolve())
            self.assertTrue(result["created"] and result["soul_written"])
            soul = soul_path.read_text(encoding="utf-8")
        self.assertEqual(soul, WORKER_SOUL_MD)
        contract = soul[soul.index("## Execution Contract"):]
        self.assertEqual(outcome_first_problems(contract, SOUL_INVARIANT), [])
        from tests.test_skill_outcome_guidance import RETIRED_MANDATES  # the swept method mandates stay out
        self.assertEqual([m for m in RETIRED_MANDATES if m in soul], [])

        product = (PLUGIN_ROOT / "docs" / "PRODUCT.md").read_text(encoding="utf-8")
        self.assertEqual(outcome_first_problems(product, PRODUCT_INVARIANT), [])
        for line in PRODUCT_INVARIANT:
            self.assertEqual(product.count(line), 1, line)  # stated once
        for heading in ("## Goals", "## Non-goals", "## Evaluate a proposal"):
            self.assertIn(heading, product)

        # Contributor guidance points to the rule without restating it.
        agents = (PLUGIN_ROOT / "AGENTS.md").read_text(encoding="utf-8")
        template = (PLUGIN_ROOT / ".github" / "pull_request_template.md").read_text(encoding="utf-8")
        self.assertIn("](docs/PRODUCT.md", agents)
        self.assertIn('"Outcomes over methods" in `docs/PRODUCT.md`', template)
        for text in (agents, template):
            for question in PRODUCT_INVARIANT[2:5]:
                self.assertNotIn(question, text)

        # Deleting the invariant or reversing it into "follow every step" is caught.
        for surface, required in ((contract, SOUL_INVARIANT), (product, PRODUCT_INVARIANT)):
            self.assertTrue(outcome_first_problems(surface.replace(required[0], ""), required))
            self.assertTrue(outcome_first_problems(surface + "\nFollow every step exactly as written.\n", required))

    def test_phase_model_resolution_precedence_and_cross_model_warning(self):
        from factonio.config.config import check_cross_model_warning, resolve_phase_model, save_settings
        from factonio.setup.profile_setup import init_factonio_profile

        with isolated_hermes_home() as home:
            # Seed root profile with default model and distinct auxiliary task slots
            (home / "config.yaml").write_text(
                """model:
  provider: openai
  default: model-default
auxiliary:
  factonio_define:
    provider: anthropic
    model: claude-planner
  factonio_implement:
    provider: openai
    model: codex-builder
  factonio_verify:
    provider: openai
    model: codex-builder
""",
                encoding="utf-8",
            )
            init_factonio_profile(PLUGIN_ROOT)

            # Without auxiliary override for watchdog, falls back to profile default
            self.assertEqual(resolve_phase_model("define")["model"], "claude-planner")
            self.assertEqual(resolve_phase_model("implement")["model"], "codex-builder")
            self.assertEqual(resolve_phase_model("watchdog")["model"], "model-default")

            # Warning fires when verify == implement
            warn = check_cross_model_warning()
            self.assertIsNotNone(warn)
            self.assertIn("same model", warn or "")

            # Per-repo override wins over auxiliary slot and clears cross-model warning
            save_settings({
                "repos": {
                    "acme-api": {
                        "slug": "acme-api",
                        "repo": "acme/api",
                        "path": str(home / "acme-api"),
                        "models": {
                            "verify": {"provider": "anthropic", "model": "claude-verifier"},
                            "verify_blackbox": {"provider": "google", "model": "gemini-tester"},
                        },
                    }
                }
            })
            v_diff = resolve_phase_model("verify", repo_slug="acme-api", subphase="verify_diff")
            v_bb = resolve_phase_model("verify", repo_slug="acme-api", subphase="verify_blackbox")
            self.assertEqual((v_diff["provider"], v_diff["model"]), ("anthropic", "claude-verifier"))
            self.assertEqual((v_bb["provider"], v_bb["model"]), ("google", "gemini-tester"))
            self.assertIsNone(check_cross_model_warning(repo_slug="acme-api"))


_EFFORT_CONFIG = """model:
  provider: openai
  default: model-default
auxiliary:
  factonio_design:
    provider: auto
    model: ""
    reasoning_effort: " XHigh "
  factonio_verify:
    provider: auto
    model: ""
    reasoning_effort: true
  factonio_define:
    reasoning_effort: "  "
  factonio_build:
    reasoning_effort: NONE
"""


class TestReasoningEffort(unittest.TestCase):
    def test_levels_match_hermes_and_normalizer_is_strict(self):
        import hermes_constants
        from factonio.config.config import REASONING_EFFORT_LEVELS, normalize_reasoning_effort

        self.assertEqual(REASONING_EFFORT_LEVELS, ("none", *hermes_constants.VALID_REASONING_EFFORTS))
        for raw, want in ((None, None), ("", None), (" \t", None), (" XHigh ", "xhigh"), ("NONE", "none"),
                          *((lvl, lvl) for lvl in REASONING_EFFORT_LEVELS)):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_reasoning_effort(raw), want)
        for bad in ("hgih", "fast", "disabled", "false", "high\x00", True, False, 0, 1, 2.5, float("nan"),
                    ["high"], {"level": "high"}, b"high"):
            with self.subTest(bad=bad), self.assertRaises(ValueError) as ctx:
                normalize_reasoning_effort(bad)
            self.assertIn("none, minimal, low, medium, high, xhigh, max, ultra", str(ctx.exception))
            self.assertNotIn("hgih", str(ctx.exception))

    def test_effort_resolves_independently_of_model_and_invalid_stops_the_chain(self):
        from factonio.config.config import resolve_phase_model, save_repos_store

        with isolated_hermes_home() as home:
            (home / "config.yaml").write_text(_EFFORT_CONFIG, encoding="utf-8")
            design = resolve_phase_model("design")
            self.assertEqual(design, {"phase": "design", "provider": "openai", "model": "model-default",
                                      "source": "profile:factonio", "reasoning_effort": "xhigh",
                                      "reasoning_effort_source": "auxiliary.factonio_design",
                                      "reasoning_effort_warning": None})
            self.assertEqual(resolve_phase_model("build")["reasoning_effort"], "none")
            define = resolve_phase_model("define")
            self.assertEqual((define["reasoning_effort"], define["reasoning_effort_source"]), (None, "unset"))
            verify = resolve_phase_model("verify")
            self.assertEqual((verify["model"], verify["reasoning_effort"], verify["reasoning_effort_source"]),
                             ("model-default", None, "invalid"))
            self.assertIn("auxiliary.factonio_verify.reasoning_effort", verify["reasoning_effort_warning"])
            self.assertIn("xhigh, max, ultra", verify["reasoning_effort_warning"])

            save_repos_store({"acme": {"repo": "acme/api", "path": str(home), "models": {
                "design": "repo-design",
                "define": {"model": "repo-define", "reasoning_effort": "low"},
                "watchdog": {"reasoning_effort": "Medium"},
                "verify_code": {"reasoning_effort": "low"},
                "verify": {"model": "repo-verify", "reasoning_effort": "high"},
                "summary": {"reasoning_effort": "hgih"},
            }}})
            design = resolve_phase_model("design", repo_slug="acme")  # (b) string entry keeps the aux effort
            self.assertEqual((design["model"], design["source"], design["reasoning_effort"],
                              design["reasoning_effort_source"]),
                             ("repo-design", "repo:acme.models.design", "xhigh", "auxiliary.factonio_design"))
            watchdog = resolve_phase_model("watchdog", repo_slug="acme")  # (c) effort-only repo entry
            self.assertEqual((watchdog["model"], watchdog["source"], watchdog["reasoning_effort"],
                              watchdog["reasoning_effort_source"]),
                             ("model-default", "profile:factonio", "medium", "repo:acme.models.watchdog"))
            code = resolve_phase_model("verify", repo_slug="acme", subphase="verify_code")  # (d) subphase first
            behavior = resolve_phase_model("verify", repo_slug="acme", subphase="verify_behavior")
            self.assertEqual((code["model"], code["reasoning_effort"], code["reasoning_effort_source"]),
                             ("repo-verify", "low", "repo:acme.models.verify_code"))
            self.assertEqual((behavior["reasoning_effort"], behavior["reasoning_effort_source"]),
                             ("high", "repo:acme.models.verify"))
            summary = resolve_phase_model("summary", repo_slug="acme")  # opt-in parity + repo-layer invalid
            self.assertEqual((summary["source"], summary["model"], summary["reasoning_effort"],
                              summary["reasoning_effort_source"]), ("off", None, None, "invalid"))
            self.assertIn("repos.acme.models.summary.reasoning_effort", summary["reasoning_effort_warning"])
            self.assertNotIn("hgih", summary["reasoning_effort_warning"])

    def test_invalid_repo_effort_does_not_fall_through_to_aux(self):
        from factonio.config.config import resolve_phase_model, save_repos_store

        with isolated_hermes_home() as home:
            (home / "config.yaml").write_text(_EFFORT_CONFIG, encoding="utf-8")
            for bad in (False, 0, "fast", ["xhigh"]):
                with self.subTest(bad=bad):
                    save_repos_store({"acme": {"repo": "acme/api", "path": str(home),
                                               "models": {"design": {"model": "m", "reasoning_effort": bad}}}})
                    res = resolve_phase_model("design", repo_slug="acme")
                    self.assertEqual((res["model"], res["reasoning_effort"], res["reasoning_effort_source"]),
                                     ("m", None, "invalid"))

    def test_models_cli_renders_effort_and_warns_on_invalid(self):
        import argparse
        import io
        import json

        from factonio.config.config import resolve_verify_panel, save_repos_store
        from factonio.entrypoints.commands import register_cli

        captured: dict[str, Any] = {}

        class _Ctx:
            def register_cli_command(self, name: str, **kw: Any) -> None:
                captured.update(kw)

        register_cli(_Ctx(), PLUGIN_ROOT)

        def run(*argv: str) -> str:
            parser = argparse.ArgumentParser(prog="hermes factonio")
            captured["setup_fn"](parser)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                captured["handler_fn"](parser.parse_args(list(argv)))
            return out.getvalue()

        with isolated_hermes_home() as home:
            (home / "config.yaml").write_text(_EFFORT_CONFIG, encoding="utf-8")
            save_repos_store({"acme": {"repo": "acme/api", "path": str(home), "models": {"verify_panel": [
                {"model": "anthropic/claude-opus-4-6", "reasoning_effort": "HIGH"}, "openai/gpt-5"]}}})
            lines = run("models", "--repo", "acme").splitlines()
            line = {ln.split()[0]: ln for ln in lines if ln.startswith("  ") and "->" in ln}
            self.assertTrue(line["design"].endswith("(profile:factonio) [reasoning_effort: xhigh]"), line["design"])
            self.assertTrue(line["define"].endswith("(profile:factonio)"), line["define"])
            self.assertTrue(line["verify"].endswith(" [reasoning_effort: invalid]"), line["verify"])
            panel = next(ln for ln in lines if "Verification Panel" in ln)
            self.assertIn("anthropic/claude-opus-4-6 [anthropic; reasoning_effort: high], openai/gpt-5 [openai] (", panel)
            warnings = [ln for ln in lines if ln.startswith("Warning:") and "reasoning_effort" in ln]
            self.assertEqual(len(warnings), 1)
            self.assertIn("auxiliary.factonio_verify.reasoning_effort", warnings[0])
            data = json.loads(run("--json", "models", "--repo", "acme"))
            self.assertEqual(data["models"]["design"]["reasoning_effort"], "xhigh")
            self.assertEqual(data["models"]["verify"]["reasoning_effort_source"], "invalid")
            self.assertEqual([e["reasoning_effort"] for e in data["verify_panel"]["entries"]], ["high", None])
            save_repos_store({"acme": {"repo": "acme/api", "path": str(home), "default_rigor": "bogus"}})
            self.assertIsNone(json.loads(run("--json", "models", "--repo", "acme"))["default_rigor"])
            save_repos_store({"acme": {"repo": "acme/api", "path": str(home), "default_rigor": "high",
                                       "models": {"verify_panel": ["openai/gpt-5"]}}})
            panel = resolve_verify_panel(repo_slug="acme")
            self.assertFalse(panel["valid"])
            warnings = [ln for ln in run("models", "--repo", "acme").splitlines() if ln.startswith("Warning:")]
            self.assertEqual(warnings[0], f"Warning: {panel['warning']}")
            self.assertIn("auxiliary.factonio_verify.reasoning_effort", warnings[1])


def _neutral_temp_base() -> str:
    """A writable temp base outside every path the link guard treats as ephemeral."""
    from factonio.setup.profile_setup import _is_ephemeral_path

    for cand in (tempfile.gettempdir(), "/tmp", "/var/tmp"):
        if os.path.isdir(cand) and os.access(cand, os.W_OK) and not _is_ephemeral_path(cand):
            return cand
    raise unittest.SkipTest("no writable temp directory outside ephemeral paths")


@contextlib.contextmanager
def _persistent_profile_home() -> Iterator[Path]:
    """isolated_hermes_home() that the guard sees as a persistent (non-temp, non-ephemeral) Hermes home."""
    with mock.patch.object(tempfile, "tempdir", _neutral_temp_base()):
        ctx = isolated_hermes_home()
        home = ctx.__enter__()
    try:
        elsewhere = str(home.parent / "not-the-system-temp-dir")
        env = {k: v for k, v in os.environ.items() if k != "HERMES_SCRATCH_DIR"}
        with mock.patch("factonio.setup.profile_setup.tempfile.gettempdir", return_value=elsewhere), \
                mock.patch.dict(os.environ, env, clear=True):
            yield home
    finally:
        ctx.__exit__(None, None, None)


class TestWorkerPluginLinkGuard(unittest.TestCase):
    def _dirs(self, home: Path) -> tuple[Path, Path]:
        stable = home.parent / "src" / "factonio"
        ephemeral = home.parent / "src" / "factonio" / ".worktrees" / "t_abc123"
        ephemeral.mkdir(parents=True)
        return stable, ephemeral

    def test_ephemeral_path_and_isolated_profile_detection(self):
        from factonio.setup.profile_setup import _is_ephemeral_path, _is_isolated_profile_dir

        with isolated_hermes_home() as home:
            self.assertTrue(_is_ephemeral_path(home / "kanban" / "workspaces" / "t_1"))
            self.assertTrue(_is_ephemeral_path("/srv/repo/.worktrees/t_1/sub"))
            self.assertTrue(_is_ephemeral_path("/srv/h/profiles/factonio/cache/scratch/x"))
            custom_ws, scratch = home.parent / "boards" / "ws", home.parent / "scr"
            with mock.patch.dict(os.environ, {
                "HERMES_KANBAN_WORKSPACES_ROOT": str(custom_ws), "HERMES_SCRATCH_DIR": str(scratch),
            }):
                self.assertTrue(_is_ephemeral_path(custom_ws / "t_9"))
                self.assertTrue(_is_ephemeral_path(scratch / "probe"))
            self.assertFalse(_is_ephemeral_path("/srv/dev/factonio"))
            self.assertFalse(_is_ephemeral_path("/srv/dev/my.worktrees-notes/cache"))
            self.assertTrue(_is_isolated_profile_dir(home / "profiles" / "factonio"))
            self.assertTrue(_is_isolated_profile_dir("/srv/repo/.worktrees/t_1/.hermes/profiles/factonio"))
        with _persistent_profile_home() as home:
            self.assertFalse(_is_isolated_profile_dir(home / "profiles" / "factonio"))

    def test_persistent_profile_refuses_ephemeral_target_without_force(self):
        from factonio.setup.profile_setup import _ensure_plugin_link, init_factonio_profile

        with _persistent_profile_home() as home:
            stable, ephemeral = self._dirs(home)
            profile_dir = home / "profiles" / "factonio"
            link = profile_dir / "plugins" / "factonio"

            fresh = init_factonio_profile(ephemeral)
            self.assertTrue(fresh["created"])
            self.assertEqual(fresh["plugin_link"]["action"], "skipped_ephemeral_guard")
            self.assertTrue(fresh["plugin_link"]["guarded"])
            self.assertIsNone(fresh["plugin_link"]["target"])
            self.assertIn("--force-link", fresh["plugin_link"]["warning"])
            self.assertEqual(fresh["warnings"], [fresh["plugin_link"]["warning"]])
            self.assertFalse(link.exists() or link.is_symlink())
            self.assertEqual(_ensure_plugin_link(profile_dir, ephemeral)["action"], "skipped_ephemeral_guard")

            first = init_factonio_profile(stable)
            self.assertEqual(first["plugin_link"]["action"], "linked")
            self.assertEqual(first["warnings"], [])

            again = init_factonio_profile(ephemeral)
            self.assertEqual(again["plugin_link"]["action"], "preserved_ephemeral_guard")
            self.assertTrue(again["plugin_link"]["guarded"])
            self.assertEqual(again["plugin_link"]["requested_target"], str(ephemeral.resolve()))
            self.assertEqual(again["warnings"], [again["plugin_link"]["warning"]])
            self.assertEqual(link.resolve(), stable.resolve())

            forced = init_factonio_profile(ephemeral, force_plugin_link=True)
            self.assertEqual(forced["plugin_link"]["action"], "linked")
            self.assertNotIn("guarded", forced["plugin_link"])
            self.assertEqual(link.resolve(), ephemeral.resolve())

            back = init_factonio_profile(stable)
            self.assertEqual(back["plugin_link"]["action"], "linked")
            self.assertEqual(link.resolve(), stable.resolve())

    def test_isolated_temp_home_may_link_ephemeral_checkout(self):
        from factonio.setup.profile_setup import init_factonio_profile

        with isolated_hermes_home() as home:
            _, ephemeral = self._dirs(home)
            res = init_factonio_profile(ephemeral)
            self.assertEqual(res["plugin_link"]["action"], "linked")
            self.assertEqual(res["warnings"], [])
            self.assertEqual((home / "profiles" / "factonio" / "plugins" / "factonio").resolve(), ephemeral.resolve())

    def test_doctor_warns_when_persistent_link_points_into_ephemeral_path(self):
        from factonio.setup.profile_setup import init_factonio_profile, run_doctor

        with _persistent_profile_home() as home:
            stable, ephemeral = self._dirs(home)
            init_factonio_profile(stable)
            doc = run_doctor(stable)
            link_check = next(c for c in doc["checks"] if c["name"] == "worker_plugin_link")
            self.assertTrue(link_check["ok"])
            self.assertNotIn("ephemeral", link_check)
            self.assertFalse(any("ephemeral path" in w for w in doc["warnings"]))

            init_factonio_profile(ephemeral, force_plugin_link=True)
            doc = run_doctor(stable)
            link_check = next(c for c in doc["checks"] if c["name"] == "worker_plugin_link")
            self.assertTrue(link_check["ok"])
            self.assertIs(link_check["ephemeral"], True)
            hits = [w for w in doc["warnings"] if "ephemeral path" in w]
            self.assertEqual(len(hits), 1)
            self.assertIn(str(ephemeral.resolve()), hits[0])

        with isolated_hermes_home() as home:
            _, ephemeral = self._dirs(home)
            init_factonio_profile(ephemeral)
            doc = run_doctor(ephemeral)
            self.assertFalse(any("ephemeral path" in w for w in doc["warnings"]))

    def test_cli_init_force_link_flag(self):
        import argparse
        import io
        import json

        from factonio.entrypoints.commands import register_cli

        class _Ctx:
            def __init__(self) -> None:
                self.cli: dict = {}

            def register_cli_command(self, name, *, help, setup_fn, handler_fn):
                self.cli[name] = (setup_fn, handler_fn)

            def __getattr__(self, name):
                return lambda *a, **kw: None

        with _persistent_profile_home() as home:
            stable, ephemeral = self._dirs(home)
            ctx = _Ctx()
            register_cli(ctx, ephemeral)
            setup_fn, handler_fn = ctx.cli["factonio"]
            parser = argparse.ArgumentParser(prog="hermes factonio")
            setup_fn(parser)

            def run(*argv: str) -> dict:
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    handler_fn(parser.parse_args(list(argv)))
                return json.loads(out.getvalue())

            guarded = run("--json", "init")
            self.assertEqual(guarded["plugin_link"]["action"], "skipped_ephemeral_guard")
            forced = run("--json", "init", "--force-link")
            self.assertEqual(forced["plugin_link"]["action"], "linked")
            self.assertEqual(
                (home / "profiles" / "factonio" / "plugins" / "factonio").resolve(), ephemeral.resolve()
            )


@contextlib.contextmanager
def _profile_env(home: Path, **env: str) -> Iterator[None]:
    """Clean profile signals (``HERMES_KANBAN_TASK``, ``HERMES_PROFILE*``) plus ``env`` overrides."""
    keys = ("HERMES_KANBAN_TASK", "HERMES_PROFILE", "HERMES_PROFILE_NAME", "HERMES_GATEWAY_PROFILE_PIN")
    with mock.patch.dict(os.environ, {"HERMES_HOME": str(home)}):
        for key in keys:
            os.environ.pop(key, None)
        os.environ.update(env)
        yield


def _plugin_settings(home: Path, body: str) -> None:
    (home / "config.yaml").write_text(
        "plugins:\n  entries:\n    factonio:\n      settings:\n" + body, encoding="utf-8")


class TestPolicyPrimitives(unittest.TestCase):
    def test_is_worker_profile_accepts_property_and_callable_profile_names(self):
        from factonio.config.config import is_worker_profile

        class _PropertyCtx:
            def __init__(self, name: str) -> None:
                self._name = name

            @property
            def profile_name(self) -> str:
                if self._name == "boom":
                    raise RuntimeError("host error")
                return self._name

        with isolated_hermes_home() as home:
            with _profile_env(home):
                self.assertFalse(is_worker_profile())
                for ctx in (_PropertyCtx("default"), _PropertyCtx("boom"), mock.MagicMock(), object()):
                    self.assertFalse(is_worker_profile(ctx), ctx)
                for ctx in (_PropertyCtx("factonio"), mock.Mock(profile_name=lambda: "factonio")):
                    self.assertTrue(is_worker_profile(ctx), ctx)
            with _profile_env(home, HERMES_KANBAN_TASK="  "):
                self.assertFalse(is_worker_profile())
            for env in ({"HERMES_KANBAN_TASK": "t_1"}, {"HERMES_PROFILE": "factonio"}):
                with _profile_env(home, **env):
                    self.assertTrue(is_worker_profile(), env)
            worker_home = home / "profiles" / "factonio"
            worker_home.mkdir(parents=True)
            with _profile_env(worker_home):
                self.assertTrue(is_worker_profile())

    def test_environ_marks_worker_table(self):
        from factonio.config.config import environ_marks_worker

        marked = (
            {"HERMES_KANBAN_TASK": "t_1"}, {"HERMES_KANBAN_WORKSPACE": "/w"}, {"HERMES_PROFILE": "factonio"},
            {"HERMES_PROFILE": " factonio "}, {"HERMES_HOME": "/r/.hermes/profiles/factonio"},
            {"HERMES_HOME": "/r/.hermes/profiles/factonio/"}, {"HERMES_HOME": "/r/profiles/x/../factonio"},
            {"HERMES_HOME": "profiles/factonio"}, {"HERMES_PROFILE": "default", "HERMES_KANBAN_WORKSPACE": "w"},
        )
        clean: tuple[dict[str, Any], ...] = (
            {}, {"HERMES_KANBAN_TASK": ""}, {"HERMES_KANBAN_WORKSPACE": " \t"}, {"HERMES_PROFILE": "default"},
            {"HERMES_PROFILE": "Factonio"}, {"HERMES_PROFILE": "factonio2"}, {"HERMES_HOME": "/r/.hermes"},
            {"HERMES_HOME": "/r/profiles/factonio/.."}, {"HERMES_HOME": "/r/profiles/factonio-x"},
            {"HERMES_HOME": "/r/factonio"}, {"HERMES_HOME": "/r/xprofiles/factonio"}, {"HERMES_HOME": ""},
            {"HERMES_KANBAN_TASK_ID": "t_1", "HERMES_KANBAN_DB": "/k.db", "HERMES_KANBAN_WORKSPACES_ROOT": "/w"},
            {"HERMES_KANBAN_TASK": None, "HERMES_PROFILE": 1, "HERMES_HOME": b"/r/profiles/factonio"},
        )
        for env in marked:
            self.assertTrue(environ_marks_worker(env), env)
        for env in clean:
            self.assertFalse(environ_marks_worker(env), env)

    def test_ancestor_environs_walks_a_fake_proc_root(self):
        from factonio.config.config import _ancestor_environs

        def proc(root: Path, pid: int, ppid: int, environ: Optional[bytes], comm: str = "python3") -> None:
            (root / str(pid)).mkdir()
            (root / str(pid) / "stat").write_bytes(f"{pid} ({comm}) S {ppid} 1 1 0 -1".encode())
            if environ is None:
                (root / str(pid) / "environ").mkdir()  # unreadable: read_bytes raises IsADirectoryError
            else:
                (root / str(pid) / "environ").write_bytes(environ)

        me = os.getpid()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc(root, me, 100, b"HERMES_KANBAN_TASK=self\0")
            proc(root, 100, 200, b"HERMES_PROFILE=factonio\0PATH=/bin\0junk\0\0EMPTY=\0", comm="evil) S 999 (x")
            proc(root, 200, 300, None)
            proc(root, 300, 0, b"HERMES_HOME=/r/profiles/factonio\0A=b=c\0")
            self.assertEqual(_ancestor_environs(root), [
                {"HERMES_PROFILE": "factonio", "PATH": "/bin", "EMPTY": ""},
                {"HERMES_HOME": "/r/profiles/factonio", "A": "b=c"},
            ])
            self.assertEqual(_ancestor_environs(root, max_depth=1), [{"HERMES_PROFILE": "factonio", "PATH": "/bin",
                                                                      "EMPTY": ""}])
            self.assertEqual(_ancestor_environs(root, max_depth=0), [])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc(root, me, 100, b"")
            proc(root, 100, 200, b"X=1\0")
            proc(root, 200, 100, b"X=2\0")  # cycle back to 100
            self.assertEqual(_ancestor_environs(root), [{"X": "1"}, {"X": "2"}])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc(root, me, 1000, b"")
            for pid in range(1000, 1040):
                proc(root, pid, pid + 1, f"N={pid}".encode())
            self.assertEqual([e["N"] for e in _ancestor_environs(root)], [str(p) for p in range(1000, 1032)])
            (root / "1000" / "stat").write_bytes(b"1000 (x) S notanint")
            self.assertEqual(_ancestor_environs(root), [{"N": "1000"}])  # malformed stat stops the walk
        self.assertEqual(_ancestor_environs(Path(tmp) / "missing"), [])  # no /proc (non-Linux): env checks only

    def test_in_worker_context_adds_env_and_ancestor_markers_without_widening_is_worker_profile(self):
        from factonio.config import config

        with isolated_hermes_home() as home:
            with _profile_env(home):
                self.assertFalse(config.in_worker_context())
                for env in ({"HERMES_KANBAN_TASK": "t_1"}, {"HERMES_PROFILE": "factonio"}):
                    with mock.patch.dict(os.environ, env):
                        self.assertTrue(config.in_worker_context(), env)
                with mock.patch.object(config, "_ancestor_environs", return_value=[{"PATH": "/bin"}]):
                    self.assertFalse(config.in_worker_context())
                ctx = mock.Mock(profile_name=lambda: "factonio")
                self.assertTrue(config.in_worker_context(ctx))
                with mock.patch.dict(os.environ, {"HERMES_KANBAN_WORKSPACE": "/w"}):
                    self.assertFalse(config.is_worker_profile())
                    self.assertTrue(config.in_worker_context())
                for anc in ({"HERMES_KANBAN_WORKSPACE": "/w"}, {"HERMES_PROFILE": "factonio"},
                            {"HERMES_HOME": str(home / "profiles" / "factonio")}):
                    with mock.patch.object(config, "_ancestor_environs", return_value=[{}, anc]):
                        self.assertFalse(config.is_worker_profile())
                        self.assertTrue(config.in_worker_context(), anc)

    def test_default_merge_policy_is_auto_only_when_explicitly_configured(self):
        from factonio.config.config import resolve_default_merge_policy

        cases = {"absent": None, "auto": "auto", "padded": "' AUTO '", "ask": "ask", "null": "null",
                 "blank": "''", "unknown": "yolo", "list": "[auto]"}
        expected = {"auto": "auto", "padded": "auto"}
        with isolated_hermes_home() as home:
            for label, value in cases.items():
                _plugin_settings(home, f"        default_merge_policy: {value}\n" if value else "        x: 1\n")
                self.assertEqual(resolve_default_merge_policy(), expected.get(label, "ask"), label)
            (home / "config.yaml").write_text("plugins: [unclosed\n", encoding="utf-8")
            self.assertEqual(resolve_default_merge_policy(), "ask")

    def test_resolve_merge_policy_fails_closed_to_ask(self):
        from factonio.config import config

        with isolated_hermes_home() as home:
            _plugin_settings(home, "        default_merge_policy: auto\n")
            config.save_repos_store({"acme": {"repo": "acme/api", "path": str(home), "merge_policy": "auto"},
                                     "legacy": {"repo": "acme/legacy", "path": str(home)}})
            resolve = config.resolve_merge_policy
            self.assertEqual(resolve(repo_slug="acme"), "auto")
            self.assertEqual(resolve(repo_slug="legacy"), "auto", "a legacy entry inherits the global default")
            self.assertEqual(resolve(repo={"merge_policy": "auto"}, override="ask"), "ask")
            self.assertEqual(resolve(repo={"merge_policy": "ask"}, override="auto"), "auto")
            for kwargs in ({}, {"repo_slug": "unknown"}, {"repo_slug": ""}, {"repo": {"merge_policy": None}},
                           {"repo": {"merge_policy": "  "}}, {"repo": {"merge_policy": "maybe"}},
                           {"override": ""}, {"override": "nope"}, {"repo": ["auto"]}):
                self.assertEqual(resolve(**kwargs), "ask", kwargs)
            with mock.patch.object(config, "get_repo", side_effect=RuntimeError("corrupt store")):
                self.assertEqual(resolve(repo_slug="acme"), "ask")
            (home / "config.yaml").write_text("plugins: [unclosed\n", encoding="utf-8")
            self.assertEqual(resolve(repo={}), "ask", "corrupt config: legacy entries fail closed")

    def test_aux_slot_reads_public_config_then_yaml_fallback(self):
        from factonio.config.config import _read_aux_slot

        with isolated_hermes_home() as home:
            (home / "config.yaml").write_text(
                "auxiliary:\n  factonio_define:\n    provider: auto\n    model: m-1\n", encoding="utf-8")
            with mock.patch.dict(sys.modules, {"agent.auxiliary_task_config": None}):
                self.assertEqual(_read_aux_slot("factonio_define"), ("", "m-1", None))
            with mock.patch("hermes_cli.config.load_config_readonly", side_effect=OSError("unreadable")):
                self.assertEqual(_read_aux_slot("factonio_define"), ("", "m-1", None))
            self.assertEqual(_read_aux_slot("factonio_missing"), ("", "", None))


class TestMultiVendorRouterInference(unittest.TestCase):
    def test_nous_and_hermes_routers_infer_underlying_vendor_families(self):
        from factonio.config.config import infer_model_vendor

        cases = [
            (("nous", "anthropic/claude-opus-5.5"), "anthropic"),
            (("nous", "openai/gpt-6.2-sol"), "openai"),
            (("nous", "google/gemini-4-neon"), "google"),
            (("nous", "x-ai/grok-4.7"), "xai"),
            (("nous", "deepseek/deepseek-v4-pro"), "deepseek"),
            (("nous", "qwen/qwen3.8-max-0902"), "qwen"),
            (("nous", "moonshotai/kimi-k3"), "moonshot"),
            (("nous", "minimax/minimax-m3"), "minimax"),
            (("nous", "z-ai/glm-5.3"), "zhipu"),
            (("nous", "xiaomi/mimo-v2.6-pro"), "xiaomi"),
            (("nous", "tencent/hy4-preview"), "tencent"),
            (("nous", "stepfun/step-3.7-flash"), "stepfun"),
            (("nous", "nvidia/nemotron-3-super-120b-a12b"), "nvidia"),
            (("nous", "meta/muse-spark-1.3"), "meta"),
            (("nous", "sakana/fugu-ultra"), "sakana"),
            (("nous", "upstage/solar-pro4"), "upstage"),
            (("nous", "nousresearch/hermes-4-405b"), "nous"),
            # Unknown/stealth models routed via Nous Portal must NOT falsely collapse to "nous".
            (("nous", "stealth/space-bunny-alpha"), None),
            (("nous-portal", "mystery-model"), None),
            # Other Hermes multi-vendor routers.
            (("kilocode", "anthropic/claude-opus-4.6"), "anthropic"),
            (("kilocode", "openai/gpt-5.4"), "openai"),
            (("kilocode", "mystery-model"), None),
            (("gmi", "zai-org/GLM-5.1-FP8"), "zhipu"),
            (("novita", "deepseek/deepseek-v3-0324"), "deepseek"),
            (("opencode-zen", "x-preview-f-free"), None),
            (("azure-foundry", "mystery-model"), None),
            (("arcee", "trinity-large-thinking"), "arcee"),
        ]
        for (provider, model), expected in cases:
            with self.subTest(provider=provider, model=model):
                self.assertEqual(infer_model_vendor(provider, model), expected)

    def test_nous_single_provider_cross_vendor_verification_and_panel(self):
        from factonio.config.config import check_cross_model_warning, save_settings, validate_verify_panel

        with isolated_hermes_home() as home:
            def configure(implement: dict[str, str], verify: dict[str, str]) -> None:
                save_settings({"repos": {"acme-api": {
                    "slug": "acme-api", "repo": "acme/api", "path": str(home / "acme-api"),
                    "models": {"implement": implement, "verify": verify},
                }}})

            # Different vendor families on the single `nous` provider => NO cross-model warning.
            for impl_model, verify_model in (
                ("anthropic/claude-opus-5.5", "openai/gpt-6.2-sol"),
                ("anthropic/claude-opus-5.5", "google/gemini-4-neon"),
                ("xiaomi/mimo-v2.6-pro", "tencent/hy4-preview"),
                ("stealth/space-bunny-alpha", "stealth/space-bunny-beta"),
            ):
                with self.subTest(impl_model=impl_model, verify_model=verify_model):
                    configure(
                        {"provider": "nous", "model": impl_model},
                        {"provider": "nous", "model": verify_model},
                    )
                    self.assertIsNone(check_cross_model_warning(repo_slug="acme-api"))

            # Same vendor family on `nous` still warns and notes single-provider routers work.
            configure(
                {"provider": "nous", "model": "anthropic/claude-opus-5.5"},
                {"provider": "nous", "model": "anthropic/claude-sonnet-5.5"},
            )
            warn = check_cross_model_warning(repo_slug="acme-api")
            self.assertIsNotNone(warn)
            self.assertIn("same vendor/model family (anthropic)", warn or "")
            self.assertIn("`nous`", warn or "")

        # High-rigor verify panel on a single `nous` provider with distinct vendor families passes.
        ok_panel = validate_verify_panel(
            ["nous/anthropic/claude-opus-5.5", "nous/openai/gpt-6.2-sol", "nous/google/gemini-4-neon"],
            source="settings.verify_panel",
        )
        self.assertTrue(ok_panel["valid"])
        self.assertEqual(ok_panel["vendors"], ["anthropic", "openai", "google"])
        self.assertIsNone(ok_panel["warning"])

        # Unknown/stealth models via `nous` fail closed rather than collapsing to vendor "nous".
        bad_panel = validate_verify_panel(
            ["nous/stealth/model-a", "nous/stealth/model-b"],
            source="settings.verify_panel",
        )
        self.assertFalse(bad_panel["valid"])
        self.assertEqual(bad_panel["vendors"], [])
        self.assertEqual(len(bad_panel["unknown_vendor_models"]), 2)
        self.assertIn("nous/anthropic/...", bad_panel["warning"] or "")


if __name__ == "__main__":
    unittest.main()
