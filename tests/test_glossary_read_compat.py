"""Glossary read-compat suite: canonical + legacy read-compatibility, the pure-core `Unit`, `Retry` and
`Workstream` closure primitives (`vocabulary`, `validators`, `store_kanban`, `config`, `trail`, `eval_skills`,
`verification`), canonical-only `max_retries` / `--max-retries` writes (historical `max_fix_rounds` read-only),
the schema-v2 -> v3 `trail.db` upgrade, canonical `models --phase`, and GLOSSARY.md copy on CLI, tool, config and
eval surfaces."""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Optional
from unittest import mock

from tests._env import PLUGIN_ROOT, init_trail_store, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.config import config
from factonio.foundation import store_kanban, validators, vocabulary
from factonio.verification import panel as verification

NON_STRINGS: tuple[Any, ...] = (None, True, False, 0, 1, 3.5, b"build", ["build"], {"phase": "build"})
RETIRED = ("Implementation", "Definition", "Diff Check", "Black-Box", "Phase 1b", "Phase 3a", "Phase 3b",
           "Deterministic Gate", "Automated Checks", "Layer A", "Layer B",
           "fix round", "repair loop", "work unit", "verify panel", "decision trail")
INVALID = (None, True, False, 0, -1, 1.5, "3", "abc", [3])


class TestVocabularyAliases(unittest.TestCase):
    def test_canonical_tables(self):
        self.assertEqual(vocabulary.PHASES, ("define", "design", "build", "verify", "watchdog", "summary"))
        self.assertEqual(vocabulary.VERIFY_PHASES, frozenset({"verify-code", "verify-behavior"}))
        self.assertEqual(vocabulary.CARD_PHASES,
                         ("define", "design", "build", "verify-code", "verify-behavior", "verify-formal",
                          "verify-specialist", "assess"))
        self.assertEqual(vocabulary.SPECIALIST_PHASE, "verify-specialist")
        self.assertNotIn(vocabulary.SPECIALIST_PHASE, vocabulary.VERIFY_PHASES)
        self.assertIn("build", vocabulary.TRAIL_PHASES)
        self.assertNotIn("implement", vocabulary.TRAIL_PHASES)

    def test_normalize_phase(self):
        for raw, want in (("build", "build"), (" BUILD ", "build"), ("implement", "build"),
                          ("verify", "verify"), ("define", "define"), ("watchdog", "watchdog")):
            self.assertEqual(vocabulary.normalize_phase(raw), want, raw)
        for bad in ("", "  ", "verify-code", "builds", "implementation", "verify_diff", *NON_STRINGS):
            with self.assertRaises(ValueError, msg=repr(bad)):
                vocabulary.normalize_phase(bad)

    def test_normalize_card_phase_canonical_and_legacy(self):
        cases = {
            "build": ("build", "BUILD", "implement", "implementation"),
            "verify-code": ("verify-code", "verify_code", "verify:code", "code-check", "code_check",
                            "verify-diff", "verify_diff", "verify:diff", "diff"),
            "verify-behavior": ("verify-behavior", "verify_behavior", "verify:behavior", "behavior-check",
                                "behavior_check", "verify-blackbox", "verify_blackbox", "verify:blackbox",
                                "blackbox", "black-box"),
            "verify-formal": ("verify-formal", "verify_formal", "verify:formal", "formal"),
            "define": ("define", "definition"),
            "design": ("design",),
        }
        for want, raws in cases.items():
            for raw in raws:
                self.assertEqual(vocabulary.normalize_card_phase(f" {raw} "), want, raw)
        for bad in ("", "verify", "watchdog", "code", "behavior", "verify-behaviour", *NON_STRINGS):
            with self.assertRaises(ValueError, msg=repr(bad)):
                vocabulary.normalize_card_phase(bad)

    def test_verify_subphase_keys(self):
        code = ("verify_code", "verify-code", "verify_diff", "verify-diff")
        behavior = ("verify_behavior", "verify-behavior", "verify_blackbox", "verify-blackbox")
        for raw in code:
            self.assertEqual(vocabulary.normalize_verify_subphase_keys(raw.upper()), code)
        for raw in behavior:
            self.assertEqual(vocabulary.normalize_verify_subphase_keys(raw), behavior)
        for bad in ("", "verify", "diff", "verify_panel", "verify-formal", *NON_STRINGS):
            with self.assertRaises(ValueError, msg=repr(bad)):
                vocabulary.normalize_verify_subphase_keys(bad)

    def test_trail_phase_normalization_and_filter_values(self):
        self.assertEqual(vocabulary.normalize_trail_phase("implement"), "build")
        for phase in vocabulary.TRAIL_PHASES:
            self.assertEqual(vocabulary.normalize_trail_phase(phase.upper()), phase)
        for bad in ("", "verify-code", "nope", *NON_STRINGS):
            with self.assertRaises(ValueError, msg=repr(bad)):
                vocabulary.normalize_trail_phase(bad)
        pairs = {"build": ("build", "implement"), "implement": ("build", "implement"),
                 "verify-code": ("verify-code", "verify-diff"), "verify-diff": ("verify-code", "verify-diff"),
                 "verify-behavior": ("verify-behavior", "verify-blackbox"),
                 "Verify-Blackbox": ("verify-behavior", "verify-blackbox")}
        for raw, want in pairs.items():
            self.assertEqual(vocabulary.trail_phase_filter_values(raw), want)
        self.assertEqual(vocabulary.trail_phase_filter_values(" merge "), ("merge",))
        self.assertEqual(vocabulary.trail_phase_filter_values("Gate"), ("Gate",))
        with self.assertRaises(ValueError):
            vocabulary.trail_phase_filter_values(None)  # type: ignore[arg-type]

    def test_canonical_glossary_phase(self):
        self.assertEqual(vocabulary.canonical_glossary_phase("implement"), "build")
        self.assertEqual(vocabulary.canonical_glossary_phase("verify-diff"), "verify-code")
        self.assertEqual(vocabulary.canonical_glossary_phase("verify-blackbox"), "verify-behavior")
        for same in ("define", "design", "build", "verify", "other"):
            self.assertEqual(vocabulary.canonical_glossary_phase(same), same)
        with self.assertRaises(ValueError):
            vocabulary.canonical_glossary_phase(1)  # type: ignore[arg-type]


class TestValidateUnitSlug(unittest.TestCase):
    def test_accepts_and_normalizes(self):
        for raw, want in (("a", "a"), ("unit-1", "unit-1"), ("Foundation-Read-Compat", "foundation-read-compat"),
                          ("0", "0"), ("a" * 64, "a" * 64), ("a-b-c9", "a-b-c9")):
            self.assertEqual(validators.validate_unit_slug(raw), want)
            self.assertEqual(validators.validate_unit_slug(validators.validate_unit_slug(raw)), want)

    def test_fails_closed(self):
        bad = ("", "   ", " a", "a ", " unit-1 ", "\u00a0a", "-a", "a-", "a_b", "a b", "a.b", "a/b", "a" * 65, "unit\n", "u\x00n", "u\x1b[31mn",
               "u\u2028n", "u\x7fn", "\x9bx", "holdout", "my-holdout-unit", "hold-out", "h\u200bi", "ünit",
               "a`b", *NON_STRINGS)
        for value in bad:
            with self.assertRaises(ValueError, msg=repr(value)):
                validators.validate_unit_slug(value)

    def test_field_name_in_error(self):
        with self.assertRaisesRegex(ValueError, "^unit_slug "):
            validators.validate_unit_slug(None, field="unit_slug")
        with self.assertRaisesRegex(ValueError, r"\\A\[a-z0-9\]"):
            validators.validate_unit_slug("Bad Slug")


def _make_kanban(path: Path, rows: list[dict[str, Any]], runs: Optional[list[dict[str, Any]]] = None) -> None:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, status TEXT, tenant TEXT, skills TEXT, "
                 "created_at REAL, result TEXT, body TEXT, assignee TEXT)")
    conn.execute("CREATE TABLE task_runs (id INTEGER PRIMARY KEY, task_id TEXT, started_at REAL, ended_at REAL, "
                 "outcome TEXT, metadata TEXT)")
    for r in rows:
        conn.execute("INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?)",
                     (r["id"], r.get("title", ""), r.get("status", "done"), r.get("workstream", "t1"), r.get("skills"),
                      r.get("created_at", 0), None, r.get("body", ""), r.get("assignee", "factonio")))
    for run in runs or []:
        conn.execute("INSERT INTO task_runs (task_id, outcome) VALUES (?, ?)", (run["task_id"], run.get("outcome")))
    conn.commit()
    conn.close()


class TestQueryWorkstreamCards(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="factonio-workstream-cards-")
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_ok_filters_workstream_and_assignee_in_order(self):
        db = self.dir / "kanban.db"
        _make_kanban(db, [
            {"id": "b", "workstream": "t1", "created_at": 2},
            {"id": "a", "workstream": "t1", "created_at": 1},
            {"id": "c", "workstream": "t2", "created_at": 0},
            {"id": "d", "workstream": "t1", "created_at": 0, "assignee": "other"},
        ], runs=[{"task_id": "a", "outcome": "completed"}, {"task_id": "a"}, {"task_id": "c"}])
        before = sorted(p.name for p in self.dir.iterdir())
        state, tasks, runs = store_kanban.query_workstream_cards(db, workstream="t1")
        self.assertEqual(state, "ok")
        self.assertEqual([t["id"] for t in tasks], ["a", "b"])
        self.assertEqual({k: len(v) for k, v in runs.items()}, {"a": 2})
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), before)
        self.assertEqual(store_kanban.query_workstream_cards(db, workstream="t9"), ("ok", [], {}))

    def test_missing_never_creates_db(self):
        db = self.dir / "nope" / "kanban.db"
        self.assertEqual(store_kanban.query_workstream_cards(db, workstream="t1"), ("missing", [], {}))
        self.assertFalse(db.exists())
        self.assertFalse(db.parent.exists())

    def test_unreadable_shapes_fail_closed(self):
        corrupt = self.dir / "corrupt.db"
        corrupt.write_bytes(b"not a sqlite database" * 64)
        empty = self.dir / "empty.db"
        empty.write_bytes(b"")
        directory = self.dir / "dir.db"
        directory.mkdir()
        dangling = self.dir / "dangling.db"
        os.symlink(self.dir / "gone.db", dangling)
        for path in (corrupt, empty, directory, dangling):
            self.assertEqual(store_kanban.query_workstream_cards(path, workstream="t1"), ("unreadable", [], {}), path.name)
        self.assertFalse((self.dir / "gone.db").exists())
        self.assertEqual(corrupt.read_bytes(), b"not a sqlite database" * 64)

    def test_injected_opener_and_bad_workstream(self):
        def boom(_path: Any) -> Any:
            raise sqlite3.OperationalError("nope")

        self.assertEqual(store_kanban.query_workstream_cards(self.dir / "x.db", workstream="t", open_ro=boom),
                         ("unreadable", [], {}))
        self.assertEqual(store_kanban.query_workstream_cards(self.dir / "x.db", workstream="t", open_ro=lambda _p: None),
                         ("missing", [], {}))
        with self.assertRaises(ValueError):
            store_kanban.query_workstream_cards(self.dir / "x.db", workstream=None)  # type: ignore[arg-type]


class TestRetryLimits(unittest.TestCase):
    def _default(self, raw: Optional[dict[str, Any]]) -> Optional[int]:
        with mock.patch.object(config, "read_plugin_settings_strict", return_value=raw):
            return config.resolve_default_max_retries()

    def test_default_precedence(self):
        self.assertIsNone(self._default(None))
        self.assertEqual(self._default({}), 3)
        self.assertEqual(self._default({"default_max_fix_rounds": 2}), 2)
        self.assertEqual(self._default({"default_max_retries": 5, "default_max_fix_rounds": 2}), 5)
        for bad in (None, True, False, 0, -1, 2.0, "4", [4]):
            self.assertIsNone(self._default({"default_max_retries": bad, "default_max_fix_rounds": 2}), bad)
            self.assertIsNone(self._default({"default_max_fix_rounds": bad}), bad)

    def test_legacy_resolver_alias_and_default_setting_are_retired(self):
        self.assertFalse(hasattr(config, "resolve_default_max_fix_rounds"))
        self.assertFalse(hasattr(validators, "resolve_retry_limit_pair"))
        self.assertEqual(config.DEFAULT_SETTINGS["default_max_retries"], 3)
        self.assertNotIn("default_max_fix_rounds", config.DEFAULT_SETTINGS)
        with self.assertRaisesRegex(ValueError, "^max_retries must be an integer >= 1; got 0$"):
            validators.validate_retry_limit(0)

    def test_repo_precedence(self):
        resolve = config.resolve_repo_max_retries
        self.assertEqual(resolve({"max_retries": 4, "max_fix_rounds": 2}, default_max=9), 4)
        self.assertEqual(resolve({"max_fix_rounds": 2}, default_max=9), 2)
        self.assertEqual(resolve({}, default_max=9), 9)
        self.assertEqual(resolve(None, default_max=6), 6)
        self.assertIsNone(resolve({}, default_max=None))
        self.assertIsNone(resolve({}, default_max=True))
        for bad in (None, True, 0, -3, 1.5, "3"):
            self.assertIsNone(resolve({"max_retries": bad, "max_fix_rounds": 2}, default_max=9), bad)
            self.assertIsNone(resolve({"max_fix_rounds": bad}, default_max=9), bad)
        with mock.patch.object(config, "read_plugin_settings_strict", return_value={"default_max_retries": 8}):
            self.assertEqual(resolve({}), 8)
        with mock.patch.object(config, "read_plugin_settings_strict", return_value=None):
            self.assertIsNone(resolve({"slug": "x"}))

    def test_real_config_is_read_only_and_corrupt_fails_closed(self):
        with isolated_hermes_home(stores=True) as home:
            cfg = home / "config.yaml"
            self.assertEqual(config.resolve_default_max_retries(), 3)
            self.assertFalse(cfg.exists())
            cfg.write_text("plugins: [unclosed\n", encoding="utf-8")
            self.assertIsNone(config.resolve_default_max_retries())
            self.assertIsNone(config.resolve_repo_max_retries({"slug": "x"}))
            self.assertEqual(cfg.read_text(encoding="utf-8"), "plugins: [unclosed\n")


class TestPhaseModelAndStaleCompat(unittest.TestCase):
    def test_build_alias_and_unknown_phase(self):
        with mock.patch.object(config, "_read_aux_slot", return_value=("", "", None)), \
                mock.patch.object(config, "_profile_default_model", return_value=("p", "m")):
            self.assertEqual(config.resolve_phase_model("build"), config.resolve_phase_model("implement"))
            self.assertEqual(config.resolve_phase_model(" Implement ")["phase"], "build")
            for bad in ("verify-code", "", None, 3):
                with self.assertRaises(ValueError):
                    config.resolve_phase_model(bad)  # type: ignore[arg-type]
            for bad_sub in ("verify_panel", "", "diff", 1):
                with self.assertRaises(ValueError):
                    config.resolve_phase_model("verify", subphase=bad_sub)  # type: ignore[arg-type]

    def test_aux_slot_order(self):
        slots = {"factonio_build": ("pb", "mb", None), "factonio_implement": ("pi", "mi", None),
                 "factonio_verify": ("", "mv", None)}
        with mock.patch.object(config, "_read_aux_slot", side_effect=lambda k: slots.get(k, ("", "", None))):
            res = config.resolve_phase_model("implement")
            self.assertEqual((res["provider"], res["model"], res["source"]), ("pb", "mb", "auxiliary.factonio_build"))
            res = config.resolve_phase_model("verify")
            self.assertEqual((res["provider"], res["model"], res["source"]), (None, "mv", "auxiliary.factonio_verify"))
        legacy = {"factonio_implement": ("pi", "mi", None)}
        with mock.patch.object(config, "_read_aux_slot", side_effect=lambda k: legacy.get(k, ("", "", None))):
            self.assertEqual(config.resolve_phase_model("build")["source"], "auxiliary.factonio_implement")

    def test_aux_effort_build_before_legacy_implement(self):
        both = {"factonio_build": ("", "", "High"), "factonio_implement": ("pi", "mi", "low")}
        with mock.patch.object(config, "_read_aux_slot", side_effect=lambda k: both.get(k, ("", "", None))):
            res = config.resolve_phase_model("implement")
            self.assertEqual((res["model"], res["source"], res["reasoning_effort"], res["reasoning_effort_source"]),
                             ("mi", "auxiliary.factonio_implement", "high", "auxiliary.factonio_build"))
        legacy = {"factonio_implement": ("", "", "low")}
        with mock.patch.object(config, "_read_aux_slot", side_effect=lambda k: legacy.get(k, ("", "", None))), \
                mock.patch.object(config, "_profile_default_model", return_value=("", "m")):
            res = config.resolve_phase_model("build")
            self.assertEqual((res["reasoning_effort"], res["reasoning_effort_source"]),
                             ("low", "auxiliary.factonio_implement"))
        bad_build = {"factonio_build": ("", "", 7), "factonio_implement": ("", "", "low")}
        with mock.patch.object(config, "_read_aux_slot", side_effect=lambda k: bad_build.get(k, ("", "", None))), \
                mock.patch.object(config, "_profile_default_model", return_value=("", "m")):
            res = config.resolve_phase_model("build")
            self.assertEqual((res["reasoning_effort"], res["reasoning_effort_source"]), (None, "invalid"))
            self.assertIn("auxiliary.factonio_build.reasoning_effort", res["reasoning_effort_warning"])

    def _repo_model(self, models: dict[str, Any], phase: str, subphase: Optional[str] = None) -> dict[str, Any]:
        repo = {"slug": "acme", "models": models}
        with mock.patch.object(config, "get_repo", return_value=repo), \
                mock.patch.object(config, "_read_aux_slot", return_value=("", "", None)), \
                mock.patch.object(config, "_profile_default_model", return_value=("", "")):
            return config.resolve_phase_model(phase, repo_slug="acme", subphase=subphase)

    def test_repo_model_key_order(self):
        both = {"build": "m-build", "implement": {"provider": "openai", "model": "m-impl"}}
        self.assertEqual(self._repo_model(both, "implement")["source"], "repo:acme.models.build")
        self.assertEqual(self._repo_model({"implement": both["implement"]}, "build")["model"], "m-impl")
        models = {"verify": "m-v", "verify_diff": "m-diff", "verify_code": {"model": " m-code ", "provider": " "},
                  "verify_blackbox": "m-bb", "verify-behavior": "m-beh"}
        res = self._repo_model(models, "verify", "verify_diff")
        self.assertEqual((res["model"], res["provider"], res["source"]), ("m-code", None, "repo:acme.models.verify_code"))
        self.assertEqual(self._repo_model(models, "verify", "verify_blackbox")["source"],
                         "repo:acme.models.verify-behavior")
        self.assertEqual(self._repo_model({"verify": "m-v", "verify_diff": " "}, "verify", "verify-code")["source"],
                         "repo:acme.models.verify")
        self.assertEqual(self._repo_model({"verify": {"model": ""}}, "verify")["source"], "unset")

    def test_stale_heartbeat_aliases(self):
        resolve = config.resolve_stale_heartbeat_minutes
        for canon, legacy in (("build", "implement"), ("verify-code", "verify-diff"),
                              ("verify-behavior", "verify-blackbox")):
            self.assertEqual(resolve(canon), resolve(legacy))
            self.assertEqual(resolve(canon, phase_overrides={legacy: 7}), 7)
            self.assertEqual(resolve(legacy, phase_overrides={canon: 8}), 8)
            self.assertEqual(resolve(legacy, phase_overrides={canon: 8, legacy: 7}), 8)
            self.assertEqual(resolve(canon, phase_overrides={canon: 0, legacy: 7}), 7)
        self.assertEqual(resolve("build"), 25)
        self.assertEqual(resolve("unknown", phase_overrides={"unknown": 3}), 3)
        self.assertEqual(resolve(None), config.DEFAULT_STALE_HEARTBEAT_MINUTES)


class TestTrailPhaseCompat(unittest.TestCase):
    def test_filter_matches_both_spellings_and_spawn_build_is_non_enacting(self):
        from factonio import trail
        from factonio.trail import audit as trail_audit

        self.assertIn("spawn_build", trail_audit._NON_ENACTING_DECISIONS)
        self.assertIn("spawn_implement", trail_audit._NON_ENACTING_DECISIONS)
        with isolated_hermes_home(stores=True):
            trail.log_decision("spawn_implement", workstream="t1", phase="implement", why="legacy")
            trail.log_decision("spawn_build", workstream="t1", phase="build", why="canonical")
            trail.log_decision("note", workstream="t1", phase="verify-diff", why="d")
            trail.log_decision("note", workstream="t1", phase="verify-code", why="c")
            trail.log_decision("land_change", workstream="t1", phase="merge", why="m")
            for spelling in ("build", "implement", " Build "):
                rows = trail.query_decisions(workstream="t1", phase=spelling)
                self.assertEqual(sorted(r["phase"] for r in rows), ["build", "implement"], spelling)
            for spelling in ("verify-code", "verify-diff"):
                rows = trail.query_decisions(workstream="t1", phase=spelling)
                self.assertEqual(sorted(r["phase"] for r in rows), ["verify-code", "verify-diff"])
            self.assertEqual([r["phase"] for r in trail.query_decisions(workstream="t1", phase="merge")], ["merge"])
            self.assertEqual(trail.query_decisions(workstream="t1", phase="verify-behavior"), [])
            self.assertEqual(trail.summarize_trail(workstream="t1", phase="build")["total"], 2)


class TestEvalSkillsPhaseCompat(unittest.TestCase):
    def test_canonical_names_share_barrier_rules(self):
        from factonio.evals import eval_skills as ev

        for canon, legacy in (("build", "implement"), ("verify-code", "verify-diff"), ("verify_code", "verify-diff"),
                              ("verify:code", "verify-diff"), ("code-check", "verify-diff"),
                              ("code_check", "verify-diff"), ("verify-behavior", "verify-blackbox"),
                              ("verify_behavior", "verify-blackbox"), ("verify:behavior", "verify-blackbox"),
                              ("behavior-check", "verify-blackbox"), ("behavior_check", "verify-blackbox")):
            self.assertEqual(ev.normalize_phase(legacy), ev.normalize_phase(canon))
            self.assertIn(ev.normalize_phase(legacy), ("build", "verify-code", "verify-behavior"))
            self.assertEqual(ev.rubric_checks(canon), ev.rubric_checks(legacy))
        self.assertEqual(ev.normalize_phase("orchestrator"), "orchestrator")
        for bad in ("unknown", "", *NON_STRINGS):
            with self.assertRaises(ValueError, msg=repr(bad)):
                ev.normalize_phase(bad)
        leak = [{"tool": "read_file", "args": {"path": "/runs/acme/holdout/s1.md"}}]
        for phase in ("build", "implement", "verify-code", "verify-diff"):
            self.assertTrue(ev.audit_barrier_leaks(leak, phase=phase)["leaked"], phase)
        src = [{"tool": "terminal", "args": {"command": "git diff HEAD~1"}}]
        for phase in ("verify-behavior", "verify-blackbox"):
            res = ev.audit_barrier_leaks(src, phase=phase)
            self.assertEqual([f["rule"] for f in res["findings"]], ["diff_inspection"], phase)
        for phase in ("build", "verify-code"):
            self.assertFalse(ev.audit_barrier_leaks(src, phase=phase)["leaked"], phase)
        self.assertEqual(ev.score_rubric_compliance(leak, phase="build")["phase"],
                         ev.score_rubric_compliance(leak, phase="implement")["phase"])

def _card(cid: str, *, phase: str = "implement", status: str = "done", unit: Optional[str] = None,
          workstream: str = "t1", created: float = 0.0, body_extra: str = "", title: Optional[str] = None) -> dict[str, Any]:
    skills = {"implement": ["factonio:implement"], "build": ["factonio:build"], "define": ["factonio:define"],
              "verify-diff": ["factonio:verify-diff"], "design": ["factonio:design"]}[phase]
    body = (f"- Unit: `{unit}`\n" if unit else "") + body_extra
    return {"id": cid, "title": title or f"[{phase}] {cid}", "status": status, "workstream": workstream,
            "skills": json.dumps(skills), "body": body, "created_at": created}


class TestClassifyAndUnitParsing(unittest.TestCase):
    def test_canonical_skills_and_titles(self):
        classify = verification.classify_phase
        self.assertEqual(classify({"skills": '["factonio:verify-code"]'}), "verify-code")
        self.assertEqual(classify({"skills": '["factonio:verify-diff"]'}), "verify-code")
        self.assertEqual(classify({"skills": '["factonio:verify-behavior"]'}), "verify-behavior")
        self.assertEqual(classify({"skills": '["factonio:verify-blackbox"]'}), "verify-behavior")
        self.assertEqual(classify({"skills": '["factonio:build"]'}), "build")
        self.assertEqual(classify({"skills": '["factonio:implement"]'}), "build")
        self.assertEqual(classify({"title": "[verify:code] acme#4"}), "verify-code")
        self.assertEqual(classify({"title": "Code Check acme#4"}), "verify-code")
        self.assertEqual(classify({"title": "[verify:diff] acme#4"}), "verify-code")
        self.assertEqual(classify({"title": "[verify:behavior] acme#4"}), "verify-behavior")
        self.assertEqual(classify({"title": "Behavior Check acme#4"}), "verify-behavior")
        self.assertEqual(classify({"title": "[verify:blackbox] acme#4"}), "verify-behavior")
        self.assertEqual(classify({"title": "[build] unit"}), "build")
        self.assertEqual(classify({"title": "[implement] unit"}), "build")
        self.assertEqual(classify({"title": "rebuild things"}), "other")

    def test_parse_unit_slug(self):
        parse = verification.parse_unit_slug
        self.assertEqual(parse("- Repository: `a/b`\n- Unit: `foundation`\n"), "foundation")
        self.assertEqual(parse("- Unit: `Mixed-Case`\r\n"), "mixed-case")
        self.assertEqual(parse("- Unit: bare-token\n"), "bare-token")
        self.assertEqual(parse("- Unit: `same`\n- Unit: same\n"), "same")
        for body in (None, 3, b"- Unit: `x`", "", "no stamp", "- Unit: two words\n", " - Unit: `indented`",
                     "- Unit: `bad slug`", "- Unit: `holdout-x`", "- Unit: `a`\n- Unit: `b`", "- Unit: ``",
                     "- Unit: `ok`\n- Unit: `-bad`", "- Unit: Bad_Token"):
            self.assertIsNone(parse(body), repr(body))

    def test_panel_lane_and_summary_carry_unit(self):
        tag = {"panel_id": "vp_1", "vendor": "openai", "model": "m"}
        task = {"id": "c1", "title": "[verify:code] x", "status": "done", "body": "- Unit: `u1`\n"}
        lane = verification.panel_lane(task, [], tag)
        self.assertEqual(lane["unit"], "u1")
        self.assertIsNone(verification.panel_lane({**task, "body": ""}, [], tag)["unit"])
        summary = verification.summarize_panel("vp_1", [{**lane, "unit": None}, lane])
        self.assertEqual(summary["unit"], "u1")
        self.assertIsNone(verification.summarize_panel("vp_1", [])["unit"])


class TestCanonicalEvidenceKeys(unittest.TestCase):
    def test_expected_panel_lane_ids_reads_canonical_keys(self):
        rows = [{"decision": "spawn_verify", "evidence": {"panel_id": "vp_1", "panel_lanes": [
            {"verify_code_task_id": "c1", "verify_behavior_task_id": "b1"},
            {"verify_diff_task_id": "c2", "verify_blackbox_task_id": "b2"},
            {"verify_code_task_id": "c3", "verify_diff_task_id": "c3"},
        ]}}]
        with mock.patch.object(verification, "query_decisions_by_name_safe", return_value=rows):
            self.assertEqual(verification.expected_panel_lane_ids("vp_1", []), ["c1", "b1", "c2", "b2", "c3"])
            self.assertIsNone(verification.expected_panel_lane_ids("vp_2", []))

    def test_mechanical_checks_row_matches_and_status_with_canonical_keys(self):
        target = {"branch": "f", "base_branch": "main", "head_sha": "a" * 40}
        match = verification._mechanical_checks_row_matches
        self.assertTrue(match(target, branch="f", base_branch="main", sha="a" * 40))
        for key in ("verify_blackbox_task_id", "verify_behavior_task_id", "blackbox_card_id", "behavior_card_id"):
            self.assertFalse(match({**target, key: "x"}, branch="f", base_branch="main", sha="a" * 40), key)
        receipt = {"ran": True, "ok": True, "hooks_ok": True}
        row = {"decision": "spawn_verify", "evidence": {"blackbox_mode": "mechanical_only",
                                                        "verify_code_task_id": "d1", "mechanical_checks_receipt": receipt,
                                                        **target}}
        standard = [{"task_id": "d1", "phase": "verify-code"}]
        with mock.patch.object(verification, "query_decisions_by_name_safe", return_value=[row]):
            self.assertEqual(verification._mechanical_only_status(
                standard, branch="f", base_branch="main", sha="a" * 40, workstream="t", trail_db=None), "pass")
            self.assertEqual(verification._mechanical_only_status(
                [{"task_id": "zz", "phase": "verify-code"}], branch="f", base_branch="main", sha="a" * 40,
                workstream="t", trail_db=None), "none")
        bad = {**row, "evidence": {**row["evidence"], "behavior_card_id": "b9"}}
        with mock.patch.object(verification, "query_decisions_by_name_safe", return_value=[bad]):
            self.assertEqual(verification._mechanical_only_status(
                standard, branch="f", base_branch="main", sha="a" * 40, workstream="t", trail_db=None), "failed")


# Hermes-written runs that spend no Unit Retry, as persisted (`task_runs` JSON text) and as decoded records.
_TP_META = {"pid": 7, "claimer": "c", "exit_kind": "terminal_provider", "exit_code": 78, "terminal_provider": True}
_TP_ERROR = "pid 7 exited on a terminal provider error (exit 78): the provider rejected this profile's credential"
EXEMPT_RUNS: tuple[dict[str, Any], ...] = (
    {"outcome": "rate_limited", "metadata": '{"pid": 7, "claimer": "c", "exit_code": 75}', "error": "quota"},
    {"outcome": "rate_limited"},
    {"outcome": "reclaimed", "metadata": None, "error": "manual_reclaim: switch model"},
    {"outcome": "reclaimed", "metadata": "{}", "error": "manual_reclaim lock=dev02:1847018"},
    {"outcome": "crashed", "metadata": json.dumps(_TP_META), "error": _TP_ERROR},
    {"outcome": "crashed", "metadata": dict(_TP_META), "error": None},
    {"outcome": "crashed", "metadata": None, "error": _TP_ERROR},
    {"outcome": "crashed", "metadata": '{"pid": 7}', "error": _TP_ERROR},
)
# Ambiguous, stray or worker-supplied evidence: each still spends a Retry.
COUNTED_RUNS: tuple[Any, ...] = (
    {}, None, "x", {"outcome": None, "error": "manual_reclaim: x"}, {"outcome": "Rate_Limited"},
    {"outcome": "completed", "metadata": dict(_TP_META)}, {"outcome": "completed", "error": "manual_reclaim: x"},
    {"outcome": "reclaimed"}, {"outcome": "reclaimed", "error": "pid 9 stale lock"},
    {"outcome": "reclaimed", "error": " manual_reclaim: x"}, {"outcome": "reclaimed", "error": "manual_reclaimed"},
    {"outcome": "reclaimed", "error": b"manual_reclaim: x"},
    {"outcome": "crashed", "error": "pid 7 exited rate-limited (quota wall) — requeued without counting a failure"},
    {"outcome": "crashed", "metadata": {"pid": 7, "exit_kind": "nonzero_exit", "exit_code": 1}, "error": _TP_ERROR},
    {"outcome": "crashed", "metadata": {**_TP_META, "terminal_provider": "true"}},
    {"outcome": "crashed", "metadata": {**_TP_META, "terminal_provider": 1}},
    {"outcome": "crashed", "metadata": {**_TP_META, "exit_code": 77}},
    {"outcome": "crashed", "metadata": {**_TP_META, "exit_code": 78.0}},
    {"outcome": "crashed", "metadata": {**_TP_META, "exit_kind": "nonzero_exit"}},
    {"outcome": "crashed", "metadata": {"exit_kind": "terminal_provider", "exit_code": 78}},
    {"outcome": "crashed", "error": _TP_ERROR.replace("exit 78", "exit 77")},
    {"outcome": "crashed", "error": "x " + _TP_ERROR}, {"outcome": "crashed", "metadata": "not json"},
    {"outcome": "timed_out"}, {"outcome": "stale"}, {"outcome": "spawn_failed"}, {"outcome": "gave_up"},
)


def insert_task_runs(db: Path, task_id: str, runs: Any) -> None:
    """Append ended ``runs`` (EXEMPT_RUNS / COUNTED_RUNS shapes) to ``task_id`` on Hermes's real board schema."""
    rows = [(task_id, r.get("outcome") or "x", r.get("outcome"), r.get("error"),
             json.dumps(r["metadata"]) if isinstance(r.get("metadata"), dict) else r.get("metadata")) for r in runs]
    with contextlib.closing(sqlite3.connect(db)) as conn, conn:
        conn.executemany("INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, error, metadata)"
                         " VALUES (?, 'factonio', ?, 1, 2, ?, ?, ?)", rows)


class TestUnitRetries(unittest.TestCase):
    def test_cli_outcome_regression(self):
        from tests.outcome_regression import check_cli_outcome

        check_cli_outcome(self, "retry-budget")

    def test_repeat_build_cards_and_runs_unify(self):
        tasks = [
            _card("a", unit="u1", created=1),
            _card("b", phase="build", unit="u1", created=2, status="running"),
            _card("c", unit="u2", created=3),
            _card("d", created=4),
            _card("e", phase="verify-diff", unit="u1", created=5),
            _card("f", unit="u1", status="cancelled", created=6),
            _card("g", unit="u1", status="cancelled", created=7),
        ]
        runs = {"a": [{}, {}], "b": [], "c": [{}], "d": [{}, {}, {}], "e": [{}, {}], "g": [{}]}
        out = verification.summarize_unit_retries(tasks, runs, max_retries=3)
        u1 = out["by_unit"]["u1"]
        self.assertEqual(u1["card_ids"], ["a", "b", "g"])
        self.assertEqual((u1["card_count"], u1["run_count"], u1["executions"], u1["retries"]), (3, 3, 4, 3))
        self.assertEqual((u1["max_retries"], u1["retries_remaining"], u1["budget_exhausted"]), (3, 0, True))
        u2 = out["by_unit"]["u2"]
        self.assertEqual((u2["executions"], u2["retries"], u2["retries_remaining"], u2["budget_exhausted"]),
                         (1, 0, 3, False))
        self.assertEqual(out["by_card"], {"a": 1, "b": 0, "c": 0, "d": 2, "e": 1, "g": 0})
        self.assertEqual((out["units_total"], out["units_with_retries"], out["total_retries"],
                          out["total_executions"], out["max_retries"]), (2, 1, 3, 5, 3))

    def test_invalid_budget_and_multi_workstream_keys(self):
        tasks = [_card("a", unit="u1", workstream="t1"), _card("b", unit="u1", workstream="t2")]
        for bad in (None, 0, -1, True, 2.0, "3"):
            out = verification.summarize_unit_retries(tasks, {}, max_retries=bad)  # type: ignore[arg-type]
            entry = out["by_unit"][("t1", "u1")]
            self.assertEqual((entry["max_retries"], entry["retries_remaining"], entry["budget_exhausted"]),
                             (None, None, None))
        self.assertEqual(set(out["by_unit"]), {("t1", "u1"), ("t2", "u1")})

    def test_malformed_inputs_fail_closed(self):
        empty = verification.summarize_unit_retries(None, None)
        self.assertEqual((empty["by_unit"], empty["by_card"], empty["units_total"]), ({}, {}, 0))
        out = verification.summarize_unit_retries([None, {"title": "x"}, _card("a", unit="u")], {"a": "oops"})
        self.assertEqual(out["by_unit"]["u"]["executions"], 1)

    def test_check_unit_retry_budget(self):
        check = verification.check_unit_retry_budget
        self.assertEqual(check(None, None), (True, ""))
        self.assertEqual(check({"executions": 0}, None), (True, ""))
        self.assertEqual(check({"executions": 1}, 3), (True, ""))
        self.assertEqual(check({"executions": 3}, 3), (True, ""))
        ok, why = check({"executions": 4}, 3)
        self.assertFalse(ok)
        self.assertIn("3 of 3 retries used", why)
        for bad_limit in (None, 0, True, 2.5):
            ok, why = check({"executions": 1}, bad_limit)  # type: ignore[arg-type]
            self.assertFalse(ok)
            self.assertIn("not a positive integer", why)
        for bad_entry in ({}, {"executions": -1}, {"executions": "2"}, {"executions": True}, ["executions"]):
            ok, why = check(bad_entry, 3)  # type: ignore[arg-type]
            self.assertFalse(ok, bad_entry)
            self.assertIn("malformed", why)

    def test_run_cause_evidence(self):
        for run in EXEMPT_RUNS:
            self.assertFalse(verification.run_spends_retry(run), run)
        for run in COUNTED_RUNS:
            self.assertTrue(verification.run_spends_retry(run), run)
        self.assertTrue(verification.run_spends_retry({"outcome": "crashed", "metadata": {**_TP_META, "exit_code": True}}))

    def test_known_interruptions_never_change_the_budget(self):
        base_tasks = [_card("a", unit="u"), _card("b", unit="u", status="blocked"), _card("c", unit="u", status="ready")]
        histories = [{"a": [{}], "b": [{}, {"outcome": "crashed"}]}, {"a": [{}]}, {"a": [{}], "b": [{}], "c": [{}, {}]}]
        for limit in (1, 2, 3, 5):
            for runs in histories:
                base = verification.summarize_unit_retries(base_tasks, runs, max_retries=limit)["by_unit"]["u"]
                for i, stop in enumerate(EXEMPT_RUNS):
                    noisy = {tid: [*r[:i % (len(r) + 1)], stop, *r[i % (len(r) + 1):]] for tid, r in runs.items()}
                    noisy["z"] = [stop, stop]
                    tasks = [*base_tasks, _card("z", unit="u", status="cancelled")]
                    out = verification.summarize_unit_retries(tasks, noisy, max_retries=limit)["by_unit"]["u"]
                    keys = ("executions", "retries", "retries_remaining", "budget_exhausted")
                    with self.subTest(limit=limit, runs=runs, stop=stop):
                        self.assertEqual({k: out[k] for k in keys}, {k: base[k] for k in keys})
                        self.assertEqual(out["run_count"], base["run_count"] + len(runs) + 2)
                        self.assertEqual(verification.check_unit_retry_budget(out, limit),
                                         verification.check_unit_retry_budget(base, limit))

    def test_retry_use_cases(self):
        summarize, check = verification.summarize_unit_retries, verification.check_unit_retry_budget
        stops = [EXEMPT_RUNS[0], EXEMPT_RUNS[1], EXEMPT_RUNS[0], EXEMPT_RUNS[1], EXEMPT_RUNS[2]]
        first = summarize([_card("a", unit="u", status="ready")], {"a": stops}, max_retries=5)["by_unit"]["u"]
        self.assertEqual((first["executions"], first["retries_remaining"], first["run_count"]), (0, 5, 5))
        self.assertEqual(check(first, 5), (True, ""))
        tasks = [_card("a", unit="u"), _card("b", unit="u", status="blocked")]
        runs: dict[str, list[Any]] = {"a": [{"outcome": "completed"}], "b": [EXEMPT_RUNS[4]]}
        entry = summarize(tasks, runs, max_retries=1)["by_unit"]["u"]
        self.assertEqual((entry["executions"], entry["retries"], check(entry, 1)), (1, 0, (True, "")))
        tasks.append(_card("c", unit="u", status="running"))
        runs["c"] = [{"outcome": "crashed", "error": "pid 9 exited with code 1"}, EXEMPT_RUNS[2]]
        entry = summarize(tasks, runs, max_retries=1)["by_unit"]["u"]
        self.assertEqual((entry["retries"], entry["retries_remaining"], entry["budget_exhausted"]), (1, 0, True))
        ok, why = check(entry, 1)
        self.assertFalse(ok)
        self.assertIn("Retry budget exhausted", why)
        other = summarize([*tasks, _card("o", unit="v")], runs, max_retries=1)["by_unit"]["v"]
        self.assertEqual((other["executions"], check(other, 1)), (1, (True, "")))

    def test_looping_unit_reaches_the_limit_and_raw_runs_stay_raw(self):
        loop = [{"outcome": "crashed", "error": "pid 1 exited with code 1"}, EXEMPT_RUNS[0], {"outcome": "blocked"}]
        out = verification.summarize_unit_retries([_card("a", unit="u", status="blocked")], {"a": loop * 3},
                                                  max_retries=5)
        entry = out["by_unit"]["u"]
        self.assertEqual((entry["run_count"], entry["executions"], entry["retries"], entry["budget_exhausted"]),
                         (9, 6, 5, True))
        self.assertEqual(out["by_card"], {"a": 8})
        self.assertFalse(verification.check_unit_retry_budget(entry, 5)[0])

    def test_rework_executions_match_the_budget(self):
        from factonio.metrics.kpi import unit_executions

        tasks = [_card("a", unit="u"), _card("b", unit="u"), _card("l"), _card("m")]
        runs = {"a": [EXEMPT_RUNS[0], {}], "b": [EXEMPT_RUNS[2]], "l": [EXEMPT_RUNS[4], {}, {}], "m": [EXEMPT_RUNS[1]]}
        budget = verification.summarize_unit_retries(tasks[:2], runs)["by_unit"]["u"]
        self.assertEqual(sorted(unit_executions(tasks, runs)), sorted([budget["executions"], 2, 0]))
        self.assertEqual(budget["executions"], 1)


def _pr(repo: Optional[str], number: Any) -> dict[str, Any]:
    return {"repo": repo, "number": number}


class TestWorkstreamClosure(unittest.TestCase):
    def test_delivery_all_units_merged(self):
        cards = [
            {**_card("a", unit="u1"), "pr": _pr("Acme/Svc", 1)},
            {**_card("b", unit="u1", status="archived"), "pr": _pr("acme/svc", 9)},
            {**_card("c"), "pr": _pr("acme/svc", 2)},
            {**_card("d", phase="verify-diff", status="done"), "pr": _pr("acme/svc", 7)},
        ]
        merged = [_pr("acme/svc", 1), _pr(None, 2)]
        res = verification.evaluate_workstream_closure("feature", cards, merged)
        self.assertEqual(res, {"closed": True, "reason": "all_units_merged", "units_total": 2, "merged_units": 2,
                               "active_cards": 0})
        res = verification.evaluate_workstream_closure(None, cards, merged[:1])
        self.assertEqual((res["closed"], res["reason"], res["merged_units"]), (False, None, 1))
        res = verification.evaluate_workstream_closure("feature", [*cards, _card("e", status="blocked")], merged)
        self.assertEqual((res["closed"], res["active_cards"], res["units_total"]), (False, 1, 3))

    def test_delivery_unit_merges_through_any_card_and_repo_mismatch(self):
        cards = [{**_card("a", unit="u1"), "pr": _pr("acme/svc", 3)}, _card("b", unit="u1")]
        self.assertTrue(verification.evaluate_workstream_closure("bug", cards, [_pr("ACME/svc", 3)])["closed"])
        self.assertFalse(verification.evaluate_workstream_closure("bug", cards, [_pr("other/svc", 3)])["closed"])
        self.assertFalse(verification.evaluate_workstream_closure("bug", [_card("x")], [_pr(None, 3)])["closed"])
        thread = [{"id": "t", "phase": "build", "status": "done", "unit": "u", "pr": _pr("a/b", 4)}]
        self.assertTrue(verification.evaluate_workstream_closure("quick", thread, [_pr("a/b", 4)])["closed"])

    def test_delivery_fail_closed_inputs(self):
        self.assertFalse(verification.evaluate_workstream_closure("feature", [], [])["closed"])
        self.assertFalse(verification.evaluate_workstream_closure("feature", None, None)["closed"])
        card = {**_card("a"), "pr": _pr("a/b", 1)}
        for bad in ([_pr("a/b", True)], [_pr("a/b", "1")], [_pr("a/b", 0)], ["a/b#1"], [_pr("a/b", 1.0)]):
            self.assertFalse(verification.evaluate_workstream_closure("feature", [card], bad)["closed"], bad)
        no_status = {**card, "status": None}
        self.assertEqual(verification.evaluate_workstream_closure("feature", [no_status], [_pr("a/b", 1)])
                         ["active_cards"], 1)

    def test_merged_pr_repo_number_only_fallback_requires_none(self):
        card = {**_card("a"), "pr": _pr("acme/service", 7)}
        self.assertTrue(verification.evaluate_workstream_closure("feature", [card], [_pr(None, 7)])["closed"])
        self.assertTrue(verification.evaluate_workstream_closure("feature", [card], [{"number": 7}])["closed"])
        for bad in (False, True, 0, 123, {}, [], "", "   ", "\t\n"):
            with self.subTest(repo=bad):
                res = verification.evaluate_workstream_closure("feature", [card], [{"repo": bad, "number": 7}])
                self.assertEqual((res["closed"], res["reason"], res["merged_units"]), (False, None, 0))

    def test_investigation(self):
        done = _card("a", phase="define")
        res = verification.evaluate_workstream_closure("investigate", [done], [], report_exists=True)
        self.assertEqual(res, {"closed": True, "reason": "investigation_complete", "units_total": 0,
                               "merged_units": 0, "active_cards": 0})
        self.assertFalse(verification.evaluate_workstream_closure("investigate", [done], [])["closed"])
        self.assertFalse(verification.evaluate_workstream_closure("investigate", [done], [], report_exists=1)["closed"])  # type: ignore[arg-type]
        self.assertFalse(verification.evaluate_workstream_closure("investigate", [], [], report_exists=True)["closed"])
        running = _card("b", phase="define", status="running")
        res = verification.evaluate_workstream_closure("investigate", [done, running], [], report_exists=True)
        self.assertEqual((res["closed"], res["active_cards"]), (False, 1))
        archived = _card("c", phase="define", status="archived")
        self.assertFalse(verification.evaluate_workstream_closure("investigate", [archived], [],
                                                                  report_exists=True)["closed"])
        self.assertTrue(verification.evaluate_workstream_closure("investigate", [done, archived], [],
                                                                 report_exists=True)["closed"])



# Canonical-only `max_retries` writes, canonical `models --phase`, and GLOSSARY.md copy on every surface.

class _FakeCtx:
    def __init__(self) -> None:
        self.cli: dict[str, Any] = {}
        self.tools: dict[str, dict[str, Any]] = {}

    def register_cli_command(self, name: str, *, help: str, setup_fn: Any, handler_fn: Any) -> None:
        self.cli[name] = {"help": help, "setup_fn": setup_fn, "handler_fn": handler_fn}

    def register_tool(self, *, name: str, toolset: str, schema: dict, handler: Any) -> None:
        self.tools[name] = {"schema": schema, "handler": handler}


def _local(home: Path, name: str = "sample") -> Path:
    local = home / "dev" / name
    (local / ".git").mkdir(parents=True, exist_ok=True)
    return local


def _register(home: Path, **kw: Any) -> dict:
    from factonio.repos import add_repo

    return add_repo("acme/sample", local_path=str(_local(home)), clone=False, inspect_remote=False, **kw)


def _store_path(home: Path) -> Path:
    return home / "plugin-data" / "factonio" / "repos.json"


def _store_bytes(home: Path) -> bytes:
    path = _store_path(home)
    return path.read_bytes() if path.exists() else b""


def _entry(home: Path) -> dict:
    return json.loads(_store_path(home).read_text(encoding="utf-8"))["acme-sample"]


def _seed_legacy(home: Path, limit: int = 9) -> None:
    """Rewrite the entry as a historical repos.json row that persisted only `max_fix_rounds`."""
    data = json.loads(_store_path(home).read_text(encoding="utf-8"))
    data["acme-sample"].pop("max_retries", None)
    data["acme-sample"]["max_fix_rounds"] = limit
    _store_path(home).write_text(json.dumps(data), encoding="utf-8")


def _no_gh(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError(f"gh must not run: {args}")


class TestRegistryAlias(unittest.TestCase):
    """`max_retries` is the only accepted Retry limit; a historical persisted `max_fix_rounds` still reads and is
    rewritten as `max_retries` on the next write."""

    def test_update_writes_canonical_key_and_migrates_legacy_entry(self):
        from factonio.config.config import resolve_repo_max_retries
        from factonio.repos import update_repo

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            for kwargs, expected in (({"max_retries": 5}, 5), ({"merge_method": "rebase"}, 9)):
                with self.subTest(kwargs=kwargs):
                    _seed_legacy(home)
                    res = update_repo("acme/sample", **kwargs)
                    self.assertEqual(res["updated_fields"], sorted(kwargs))
                    entry = _entry(home)
                    self.assertEqual(entry["max_retries"], expected)
                    self.assertNotIn("max_fix_rounds", entry)
                    self.assertNotIn("max_fix_rounds", res["repo"])
                    self.assertEqual(resolve_repo_max_retries(entry), expected)

    def test_update_fails_closed_with_zero_writes(self):
        from factonio.repos import update_repo

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            before = _store_bytes(home)
            for bad in INVALID:
                with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "max_retries"):
                    update_repo("acme/sample", max_retries=bad)
            for kwargs in ({"max_fix_rounds": 2}, {"max_fix_rounds": 2, "max_retries": 2}):
                with self.subTest(kwargs=kwargs), self.assertRaises(TypeError):
                    update_repo("acme/sample", **kwargs)
            self.assertEqual(_store_bytes(home), before)

    def test_add_persists_canonical_key_and_inherits_legacy_limit(self):
        with isolated_hermes_home(stores=True) as home:
            res = _register(home, max_retries=4)
            self.assertEqual(res["repo"]["max_retries"], 4)
            self.assertNotIn("max_fix_rounds", _entry(home))
            _seed_legacy(home, 6)
            self.assertEqual(_register(home)["repo"]["max_retries"], 6)
            self.assertNotIn("max_fix_rounds", _entry(home))
            self.assertEqual(_register(home, merge_policy="ask")["repo"]["max_retries"], 6)

    def test_add_fails_closed_before_any_gh_call_or_write(self):
        from factonio.repos import add_repo

        with isolated_hermes_home(stores=True) as home, mock.patch("factonio.repos._run_gh", side_effect=_no_gh):
            local = _local(home)
            for bad in INVALID:
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    add_repo("acme/sample", local_path=str(local), clone=True, inspect_remote=True, max_retries=bad)
            with self.assertRaises(TypeError):
                add_repo("acme/sample", local_path=str(local), clone=True, inspect_remote=True, max_fix_rounds=2)
            self.assertFalse(_store_path(home).exists())

    def test_editable_fields_are_canonical(self):
        from factonio.repos import AGENT_EDITABLE_REPO_FIELDS, EDITABLE_REPO_FIELDS

        self.assertIn("max_retries", EDITABLE_REPO_FIELDS)
        self.assertNotIn("max_fix_rounds", EDITABLE_REPO_FIELDS)
        self.assertEqual(AGENT_EDITABLE_REPO_FIELDS, ("merge_method", "max_retries", "default_branch", "design_provider"))


def _tools() -> dict[str, dict[str, Any]]:
    from factonio.entrypoints.agent_tools import register_tools

    ctx = _FakeCtx()
    register_tools(ctx)
    return ctx.tools


def _call(tools: dict, name: str, args: dict) -> dict:
    return json.loads(tools[name]["handler"](args))


class TestAgentToolAlias(unittest.TestCase):
    def test_tool_names_are_stable(self):
        try:
            import hermes_yaml as yaml
        except ImportError:
            import yaml
        manifest = yaml.safe_load((PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8"))
        self.assertEqual(len(manifest["provides_tools"]), 20)
        self.assertEqual(sorted(_tools()), sorted(manifest["provides_tools"]))

    def test_schemas_expose_only_max_retries(self):
        tools = _tools()
        self.assertIn("factonio_spawn_build", tools)
        self.assertNotIn("factonio_spawn_implement", tools)
        for name in ("factonio_add_repo", "factonio_update_repo"):
            props = tools[name]["schema"]["parameters"]["properties"]
            self.assertEqual(props["max_retries"]["type"], "integer")
            self.assertEqual(props["max_retries"]["minimum"], 1)
            self.assertNotIn("max_fix_rounds", props)
            self.assertNotIn("max_fix_rounds", json.dumps(tools[name]["schema"]))

    def test_update_tool_alias_and_fail_closed(self):
        tools = _tools()
        with isolated_hermes_home(stores=True) as home:
            _register(home)
            _seed_legacy(home)
            res = _call(tools, "factonio_update_repo", {"repo": "acme/sample", "max_retries": 4})
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["updated_fields"], ["max_retries"])
            self.assertEqual(_entry(home)["max_retries"], 4)
            self.assertNotIn("max_fix_rounds", _entry(home))
            before = _store_bytes(home)
            cases = [{key: bad} for key in ("max_retries", "max_fix_rounds") for bad in INVALID]
            cases += [{"max_fix_rounds": 4}, {"max_fix_rounds": 4, "max_retries": 4}]
            for extra in cases:
                with self.subTest(extra=extra):
                    res = _call(tools, "factonio_update_repo", {"repo": "acme/sample", **extra})
                    self.assertFalse(res["ok"])
                    self.assertTrue(res["error"])
            self.assertEqual(_store_bytes(home), before)

    def test_add_tool_forwards_by_key_presence(self):
        tools = _tools()
        with isolated_hermes_home(stores=True) as home, mock.patch("factonio.repos._run_gh", side_effect=_no_gh):
            local = str(_local(home))
            cases = [{"max_retries": bad} for bad in INVALID] + [{"max_fix_rounds": bad} for bad in INVALID]
            cases += [{"max_fix_rounds": 2}, {"max_fix_rounds": 2, "max_retries": 2}]
            for extra in cases:
                with self.subTest(extra=extra):
                    res = _call(tools, "factonio_add_repo", {"repo": "acme/sample", "local_path": local, **extra})
                    self.assertFalse(res["ok"])
            self.assertFalse(_store_path(home).exists())

        with isolated_hermes_home(stores=True) as home, mock.patch("factonio.repos.inspect_github_repo", return_value={
            "repo": "acme/sample", "url": "https://github.com/acme/sample", "default_branch": "main",
            "required_checks": [], "has_required_checks": False,
        }):
            res = _call(tools, "factonio_add_repo",
                        {"repo": "acme/sample", "local_path": str(_local(home)), "clone": False, "max_retries": 2})
            self.assertTrue(res["ok"], res)
            self.assertEqual(_entry(home)["max_retries"], 2)

    def test_tool_copy_uses_glossary_terms(self):
        def texts(node: Any) -> list[str]:
            if isinstance(node, dict):
                own = [node["description"]] if isinstance(node.get("description"), str) else []
                return own + [t for v in node.values() for t in texts(v)]
            if isinstance(node, list):
                return [t for v in node for t in texts(v)]
            return []

        for name, tool in _tools().items():
            for text in texts(tool["schema"]):
                for retired in RETIRED:
                    self.assertNotIn(retired, text, f"{name}: retired {retired!r} in {text!r}")
        descriptions = " ".join(t["schema"]["description"] for t in _tools().values())
        for term in ("Build Card", "Code Check", "Behavior Check", "Verification Panel", "Workstream", "Unit"):
            self.assertIn(term, descriptions)


class _Cli:
    def __init__(self) -> None:
        from factonio.entrypoints.commands import register_cli

        ctx = _FakeCtx()
        register_cli(ctx, PLUGIN_ROOT)
        self.entry = ctx.cli["factonio"]
        self.parser = argparse.ArgumentParser(prog="hermes factonio")
        self.entry["setup_fn"](self.parser)

    def __call__(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                self.entry["handler_fn"](self.parser.parse_args(list(argv)))
            except SystemExit as exc:
                code = int(exc.code or 0)
        return code, out.getvalue(), err.getvalue()

    def subcommands(self) -> list[str]:
        action = next(a for a in self.parser._actions if isinstance(a, argparse._SubParsersAction))
        return sorted(action.choices)


class TestCliAlias(unittest.TestCase):
    def test_update_and_edit_accept_alias(self):
        with isolated_hermes_home(stores=True) as home:
            _register(home)
            run = _Cli()
            _seed_legacy(home)
            code, out, err = run("update", "acme/sample", "--max-retries", "5")
            self.assertEqual(code, 0, err)
            self.assertIn("Max retries: 5", out)
            self.assertNotIn("fix rounds", out)
            self.assertEqual(_entry(home)["max_retries"], 5)
            self.assertNotIn("max_fix_rounds", _entry(home))
            code, out, _ = run("--json", "edit", "acme-sample", "--max-retries", "6")
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["updated_fields"], ["max_retries"])
            code, out, _ = run("list")
            self.assertIn("max_retries=6", out)

    def test_invalid_or_conflicting_exit_1_with_zero_writes(self):
        with isolated_hermes_home(stores=True) as home, mock.patch("factonio.repos._run_gh", side_effect=_no_gh):
            _register(home)
            run = _Cli()
            before = _store_bytes(home)
            bad_flags = [["--max-retries", v] for v in ("0", "-1", "abc", "1.5", "")]
            for cmd in ("update", "edit"):
                for flags in bad_flags:
                    with self.subTest(cmd=cmd, flags=flags):
                        code, out, _ = run("--json", cmd, "acme/sample", *flags)
                        self.assertEqual(code, 1)
                        res = json.loads(out)
                        self.assertFalse(res["ok"])
                        self.assertRegex(res["error"], r"max_retries")
                        code, _, err = run(cmd, "acme/sample", *flags)
                        self.assertEqual(code, 1)
                        self.assertIn("Error:", err)
                for flags in (["--max-fix-rounds", "2"], ["--max-fix-rounds", "2", "--max-retries", "2"]):
                    with self.subTest(cmd=cmd, retired=flags):
                        code, _, err = run(cmd, "acme/sample", *flags)
                        self.assertEqual(code, 2)
                        self.assertIn("unrecognized arguments: --max-fix-rounds", err)
            self.assertEqual(_store_bytes(home), before)

    def test_add_alias_and_fail_closed(self):
        with isolated_hermes_home(stores=True) as home, mock.patch("factonio.repos._run_gh", side_effect=_no_gh):
            run = _Cli()
            local = str(_local(home))
            for flags in (["--max-retries", "0"], ["--max-retries", "two"], ["--max-fix-rounds", "2"]):
                with self.subTest(flags=flags):
                    code, out, _ = run("--json", "add", "acme/sample", "--path", local, *flags)
                    self.assertEqual(code, 2 if "--max-fix-rounds" in flags else 1)
                    if code == 1:
                        self.assertFalse(json.loads(out)["ok"])
            self.assertFalse(_store_path(home).exists())

        with isolated_hermes_home(stores=True) as home, mock.patch("factonio.repos.inspect_github_repo", return_value={
            "repo": "acme/sample", "url": "https://github.com/acme/sample", "default_branch": "main",
            "required_checks": [], "has_required_checks": False,
        }):
            code, out, err = _Cli()("add", "acme/sample", "--path", str(_local(home)), "--no-clone", "--max-retries", "4")
            self.assertEqual(code, 0, err)
            self.assertIn("Max retries: 4", out)
            self.assertEqual(_entry(home)["max_retries"], 4)

    def test_subcommands_are_stable(self):
        expected = {"add", "update", "edit", "remove", "list", "models", "trail", "eval", "metrics", "status", "verify"}
        self.assertTrue(expected <= set(_Cli().subcommands()))
        source = (PLUGIN_ROOT / "src/factonio/entrypoints/commands.py").read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r"\badd_parser\(", source)), 32)

    def test_help_text_uses_glossary_terms(self):
        cli = _Cli()
        action = next(a for a in cli.parser._actions if isinstance(a, argparse._SubParsersAction))
        for retired in RETIRED:
            self.assertNotIn(retired, cli.parser.format_help(), f"root help: retired {retired!r}")
        for name, sub in action.choices.items():
            text = sub.format_help()
            for retired in RETIRED:
                self.assertNotIn(retired, text, f"{name}: retired {retired!r}")
        update_help = action.choices["update"].format_help()
        self.assertIn("--max-retries", update_help)
        self.assertNotIn("--max-fix-rounds", action.choices["add"].format_help())
        trail_help = next(a.help for a in action.choices["trail"]._actions if a.dest == "phase")
        for name in ("build", "verify-code", "verify-behavior"):
            self.assertIn(name, trail_help)


class TestModelsPhase(unittest.TestCase):
    def test_models_human_output_shows_build(self):
        with isolated_hermes_home(stores=True):
            code, out, _ = _Cli()("models")
            self.assertEqual(code, 0)
            labels = [line.split("->")[0].strip() for line in out.splitlines() if "->" in line and "(" in line]
            self.assertIn("build", labels)
            self.assertNotIn("implement", labels)

    def test_models_json_without_phase_keeps_contract(self):
        with isolated_hermes_home(stores=True):
            code, out, _ = _Cli()("--json", "models")
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertEqual(set(payload), {"models", "warning", "verify_panel", "default_rigor"})
            self.assertEqual(list(payload["models"]), ["define", "design", "build", "verify", "watchdog", "summary"])

    def test_models_phase_accepts_canonical_and_legacy(self):
        cli = _Cli()
        with isolated_hermes_home(stores=True):
            for raw, key, label in (("build", "build", "build"), ("implement", "build", "build"),
                                    ("verify-code", "verify", "verify-code"), ("verify-diff", "verify", "verify-code"),
                                    ("verify-behavior", "verify", "verify-behavior"),
                                    ("verify-blackbox", "verify", "verify-behavior"),
                                    ("define", "define", "define"), ("watchdog", "watchdog", "watchdog")):
                with self.subTest(raw=raw):
                    code, out, _ = cli("--json", "models", "--phase", raw)
                    self.assertEqual(code, 0)
                    payload = json.loads(out)
                    self.assertEqual(list(payload["models"]), [key])
                    self.assertEqual(payload["phase"], label)
                    code, out, _ = cli("models", "--phase", raw)
                    self.assertEqual(code, 0)
                    rows = [line for line in out.splitlines() if "->" in line and "(" in line]
                    self.assertEqual(rows[0].split("->")[0].strip(), label)

    def test_models_phase_subphase_reads_repo_override(self):
        cli = _Cli()
        with isolated_hermes_home(stores=True) as home:
            _register(home)
            data = json.loads(_store_path(home).read_text(encoding="utf-8"))
            data["acme-sample"]["models"] = {"verify_diff": "acme/coder-1", "verify": "acme/generic-1"}
            _store_path(home).write_text(json.dumps(data), encoding="utf-8")
            for raw in ("verify-code", "verify-diff"):
                code, out, _ = cli("--json", "models", "--repo", "acme-sample", "--phase", raw)
                self.assertEqual(code, 0)
                self.assertIn("coder-1", json.loads(out)["models"]["verify"]["model"])
            code, out, _ = cli("--json", "models", "--repo", "acme-sample", "--phase", "verify-behavior")
            self.assertIn("generic-1", json.loads(out)["models"]["verify"]["model"])

    def test_models_warnings_use_glossary_terms(self):
        cases = (
            ({"factonio_implement": {"provider": "anthropic", "model": "claude-x"},
              "factonio_verify": {"provider": "anthropic", "model": "claude-x"}}, "Verify uses the same model as Build"),
            ({"factonio_implement": {"provider": "anthropic", "model": "claude-x"},
              "factonio_verify": {"provider": "anthropic", "model": "claude-y"}}, "Build (anthropic/claude-x) use the same"),
        )
        for aux, expected in cases:
            with self.subTest(expected=expected), isolated_hermes_home(stores=True) as home:
                (home / "config.yaml").write_text(json.dumps({"auxiliary": aux}), encoding="utf-8")
                code, out, _ = _Cli()("models")
                self.assertEqual(code, 0)
                self.assertIn(expected, out)
                for retired in RETIRED:
                    self.assertNotIn(retired, out)

    def test_models_unknown_phase_fails_closed(self):
        cli = _Cli()
        with isolated_hermes_home(stores=True):
            for raw in ("nope", "verify-formal", "", "gate"):
                with self.subTest(raw=raw):
                    code, out, _ = cli("--json", "models", "--phase", raw)
                    self.assertEqual(code, 1)
                    self.assertFalse(json.loads(out)["ok"])
                    code, _, err = cli("models", "--phase", raw)
                    self.assertEqual(code, 1)
                    self.assertIn("Unknown phase", err)


class TestConfigAndEvalCopy(unittest.TestCase):
    def test_aux_task_specs_copy(self):
        from factonio.config.config import AUX_TASK_SPECS

        self.assertEqual([s["key"] for s in AUX_TASK_SPECS],
                         ["factonio_define", "factonio_design", "factonio_build", "factonio_verify",
                          "factonio_watchdog", "factonio_summary", "factonio_evidence"])
        self.assertEqual([s["phase"] for s in AUX_TASK_SPECS],
                         ["define", "design", "build", "verify", "watchdog", "summary", "evidence"])
        self.assertEqual([s["display_name"] for s in AUX_TASK_SPECS],
                         ["Factonio: Define", "Factonio: Design", "Factonio: Build", "Factonio: Verify",
                          "Factonio: Watchdog", "Factonio: Summary", "Factonio: Evidence"])
        for spec in AUX_TASK_SPECS:
            for retired in RETIRED:
                self.assertNotIn(retired, spec["description"])

    def test_eval_phase_help_and_render(self):
        from factonio.evals import eval_skills

        parser = argparse.ArgumentParser()
        eval_skills.add_eval_arguments(parser)
        text = next(a.help for a in parser._actions if a.dest == "phase")
        for name in ("build", "verify-code", "verify-behavior", "implement", "verify-diff", "verify-blackbox"):
            self.assertIn(name, text)

    def test_eval_render_shows_canonical_phase(self):
        from factonio.evals import eval_skills

        with isolated_hermes_home(stores=True) as home:
            transcript = home / "t.jsonl"
            transcript.write_text(json.dumps({"role": "assistant", "content": "done"}) + "\n", encoding="utf-8")
            for phase in ("build", "implement"):
                parser = argparse.ArgumentParser()
                eval_skills.add_eval_arguments(parser)
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = eval_skills.run_eval_cli(parser.parse_args(["audit", str(transcript), "--phase", phase]))
                self.assertIn("(build,", out.getvalue())
                self.assertNotIn("(implement,", out.getvalue())
                self.assertEqual(code, 0)
            res = eval_skills.audit_barrier_leaks([], phase="implement")
            self.assertEqual(res["phase"], "build")

    TRACK1_RETIRED = re.compile(r"(?i)\bphase 3[ab]\b|deterministic gate|automated checks|\blayer[- ][ab]\b")
    TRACK1_AVOID = {"Mechanical Verification": ("Phase 3a", "Deterministic Gate", "Automated Checks"),
                    "AI Verification": ("Phase 3b",), "Mechanical Checks": ("Layer A",), "Exploratory Checks": ("Layer B",)}

    def test_track1_retired_verification_aliases_blocked_outside_glossary_avoid_lists(self):
        import factonio
        from factonio.evals.eval_skills import score_skill_contract

        glossary_path = PLUGIN_ROOT / "GLOSSARY.md"
        if glossary_path.is_file():
            glossary = glossary_path.read_text(encoding="utf-8")
            for term, aliases in self.TRACK1_AVOID.items():
                avoid = glossary.split(f"**{term}**:\n", 1)[1].split("\n\n", 1)[0].split("_Avoid_:", 1)[1]
                for alias in aliases:
                    self.assertIn(alias, avoid, term)
        rels = ["README.md", "AGENTS.md", "CONTRIBUTING.md", "SECURITY.md", ".github/pull_request_template.md",
                ".factonio/verify.md", ".factonio/harness.json"]
        rels += [p.relative_to(PLUGIN_ROOT).as_posix() for p in (PLUGIN_ROOT / "docs").rglob("*.md")]
        rels += [p.relative_to(PLUGIN_ROOT).as_posix() for p in (PLUGIN_ROOT / "skills").rglob("*.md")]
        texts = {rel: (PLUGIN_ROOT / rel).read_text(encoding="utf-8") for rel in rels if (PLUGIN_ROOT / rel).is_file()}
        texts["ORCHESTRATOR_PROMPT_SECTION"] = factonio.ORCHESTRATOR_PROMPT_SECTION
        texts["skill contracts"] = json.dumps([c["missing"] for skill in factonio.SKILL_NAMES
                                                for c in score_skill_contract(skill, "")["checks"]])
        code_span = re.compile(r"```.*?```|`[^`\n]*`", re.DOTALL)
        for rel, text in texts.items():
            with self.subTest(surface=rel):
                self.assertEqual(self.TRACK1_RETIRED.findall(code_span.sub("", text)), [])
        contracts = texts["skill contracts"]
        for stale in ("phase_3a", "layer_a", "deterministic_verify", "Phase 3", "Layer B"):
            self.assertNotIn(stale, contracts)
        self.assertTrue(self.TRACK1_RETIRED.search("a Layer-B skip under the phase 3a receipt"))
        self.assertIsNone(self.TRACK1_RETIRED.search(code_span.sub("", "Layer 2, `Automated checks`, Phase 1b Design")))


class TestDashboardPatchAlias(unittest.TestCase):
    def _client(self) -> Any:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        spec = importlib.util.spec_from_file_location("factonio_alias_plugin_api", PLUGIN_ROOT / "dashboard" / "plugin_api.py")
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        app = FastAPI()
        app.include_router(mod.router, prefix="/api/plugins/factonio")
        return TestClient(app)

    def test_patch_accepts_only_max_retries_and_fails_closed(self):
        with isolated_hermes_home(stores=True) as home:
            _register(home)
            client = self._client()
            url = "/api/plugins/factonio/repos/acme-sample"
            keys_before = set(client.get("/api/plugins/factonio/repos").json())
            _seed_legacy(home, 4)
            self.assertEqual(client.get("/api/plugins/factonio/repos").json()["repos"][0]["max_retries"], 4)
            self.assertEqual(client.patch(url, json={"max_retries": 5}).status_code, 422)
            r = client.patch(url, json={"max_retries": 5, "confirmed": True})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["repo"]["max_retries"], 5)
            self.assertNotIn("max_fix_rounds", r.json()["repo"])
            self.assertNotIn("max_fix_rounds", _entry(home))
            before = _store_bytes(home)
            bodies = [{key: bad} for key in ("max_retries", "max_fix_rounds") for bad in INVALID]
            for body in bodies + [{"max_fix_rounds": 6}, {"max_fix_rounds": 6, "max_retries": 6}]:
                with self.subTest(body=body):
                    r = client.patch(url, json={**body, "confirmed": True})
                    self.assertEqual(r.status_code, 422, r.text)
            self.assertEqual(_store_bytes(home), before)
            listing = client.get("/api/plugins/factonio/repos").json()
            self.assertEqual(set(listing), keys_before)
            self.assertEqual(listing["defaults"]["max_retries"], 3)
            self.assertNotIn("max_fix_rounds", listing["defaults"])



def _reference_drop_controls(text: str, keep: frozenset) -> str:
    """The original per-character `vocabulary._drop_controls` rule, kept verbatim as the parity oracle."""
    import unicodedata

    out = []
    for ch in text:
        if ch in keep:
            out.append(ch)
        elif ch in "\t\n\r":
            out.append(" " if not keep else ch)
        elif unicodedata.category(ch) in ("Zl", "Zp"):
            out.append(" ")
        elif unicodedata.category(ch).startswith("C") or ord(ch) in vocabulary._INVISIBLE:
            continue
        else:
            out.append(ch)
    return "".join(out)


class TestDropControlsCodepointParity(unittest.TestCase):
    """`_drop_controls`'s `str.translate` tables match the per-character rule on every code point 0..0x10FFFF."""

    KEEPS = (frozenset(), vocabulary._ANSI_SYNTAX, frozenset("\t\x00\x1b\x85\u200b\u2028\ud800\ufe0f\U000e0100a"))

    def test_every_code_point_alone_and_together(self):
        every = [chr(cp) for cp in range(0x110000)]
        for keep in self.KEEPS:
            expected = [_reference_drop_controls(ch, keep) for ch in every]
            got = [vocabulary._drop_controls(ch, keep) for ch in every]
            mismatched = [hex(cp) for cp, (a, b) in enumerate(zip(got, expected, strict=True)) if a != b]
            self.assertEqual(mismatched, [], sorted(keep))
            self.assertEqual(vocabulary._drop_controls("".join(every), keep), "".join(expected))
            ascii_text = "".join(every[:128]) * 3
            self.assertEqual(vocabulary._drop_controls(ascii_text, keep), _reference_drop_controls(ascii_text, keep))

class TestHistoricalMergeRows(unittest.TestCase):
    """Pre-rename ``merge_pr`` rows settle only positive integer Changes; ``land_change`` never reads ``pr_number``."""

    @staticmethod
    def _extract(decision: str, ev: Any) -> Any:
        from factonio.trail.decisions import _extract_merged_pr

        row = {"decision": decision, "repo_slug": "omnim-ai/factonio", "evidence_json": json.dumps(ev)}
        return _extract_merged_pr(row, {})

    def test_historical_merge_pr_reads_positive_int_change_id_or_pr_number_only(self):
        hit = {"repo": "omnim-ai/factonio", "number": 203}
        self.assertEqual(self._extract("merge_pr", {"pr_number": 203}), hit)
        self.assertEqual(self._extract("merge_pr", {"change_id": 203, "pr_number": 9}), hit)
        branch = {"change_id": "feat/x", "repo": "local/app", "base_branch": "main", "head_sha": "a" * 40}
        for ev in ({"pr_number": "203"}, {"pr_number": True}, {"pr_number": 203.0}, {"pr_number": 0},
                   {"pr_number": -2}, {}, branch, {"change_id": None, "pr_number": 203}):
            self.assertIsNone(self._extract("merge_pr", ev), ev)
        self.assertEqual(self._extract("land_change", branch)["change_id"], "feat/x")

    def test_land_change_never_falls_back_to_pr_number(self):
        self.assertIsNone(self._extract("land_change", {"pr_number": 203}))
        self.assertEqual(self._extract("land_change", {"change_id": 7})["number"], 7)

    def test_governing_projection_of_merge_pr_is_numeric_and_path_free(self):
        from factonio.metrics.workstream_summary import public_governing_row

        ev = {"pr_number": 203, "repo": "omnim-ai/factonio", "head_sha": "a" * 40,
              "url": "https://github.com/omnim-ai/factonio/pull/203", "worktree": "/home/u/wt"}
        self.assertEqual(public_governing_row({"decision": "merge_pr", "evidence": ev})["evidence"],
                         {"pr_number": 203, "repo": "omnim-ai/factonio",
                          "url": "https://github.com/omnim-ai/factonio/pull/203"})
        for bad in (0, -1, True, "203"):
            self.assertEqual(public_governing_row({"decision": "merge_pr", "evidence": {"pr_number": bad}})["evidence"],
                             {})
        # A present-but-invalid canonical change_id never leaves a usable legacy pr_number fallback behind.
        for bad in (None, "feat/x", True, 0, -1, 5.5):
            ev = {"change_id": bad, "pr_number": 203, "repo": "omnim-ai/factonio"}
            self.assertEqual(public_governing_row({"decision": "merge_pr", "evidence": ev})["evidence"],
                             {"repo": "omnim-ai/factonio"}, bad)
            self.assertIsNone(self._extract("merge_pr", ev), bad)

    def test_retired_names_stay_reserved_and_pr_gate_is_routine(self):
        from factonio.trail.decisions import RESERVED_SYSTEM_DECISIONS
        from factonio.trail.store import _ROUTINE_DECISIONS

        for name in ("merge_pr", "publish_pr", "pr_gate", "restack_pr", "close_pr"):
            self.assertIn(name, RESERVED_SYSTEM_DECISIONS)
        self.assertEqual(set(_ROUTINE_DECISIONS), {"change_gate", "pr_gate", "bootstrap_verify"})


class TestCountersignGoverningProjection(unittest.TestCase):
    """`public_governing_row` for `countersign_rejection`: strict evidence grammar plus owner `actor` and path-free `why`."""

    EV = {"schema_version": 1, "repo": "omnim-ai/factonio", "forge": "github", "change_id": 252, "head_sha": "A" * 40,
          "base_branch": "main", "verify_card_ids": ["t_va", "t_vb"], "panel_id": "vp_abc",
          "verdicts": {"t_va": "reject"}, "panel_consensus": "reject", "live_state": "merged"}

    def _row(self, **row: Any) -> dict[str, Any]:
        from factonio.metrics.workstream_summary import public_governing_row

        return public_governing_row({"decision": "countersign_rejection", "result": "countersigned", "actor": "cli",
                                     "why": "owner accepts the flaky e2e risk", "evidence": self.EV, **row})

    def test_projects_only_the_allowlisted_identity_fields(self):
        out = self._row(is_superseded=True)
        self.assertEqual(out["evidence"], {"change_id": 252, "repo": "omnim-ai/factonio", "head_sha": "a" * 40,
                                           "verify_card_ids": ["t_va", "t_vb"], "panel_id": "vp_abc"})
        self.assertEqual((out["actor"], out["why"], out["is_superseded"], out["result"]),
                         ("cli", "owner accepts the flaky e2e risk", True, "countersigned"))
        self.assertEqual(self._row(actor="human", evidence={**self.EV, "change_id": "feat/x"})["evidence"]["change_id"],
                         "feat/x")

    def test_unsafe_values_become_null_or_are_dropped(self):
        bad_ev = {**self.EV, "change_id": True, "repo": "file:///srv/private/repo", "head_sha": "a" * 12,
                  "verify_card_ids": ["t_ok", "/srv/private/x", 7, "holdout dir"], "panel_id": "../vp"}
        self.assertEqual(self._row(evidence=bad_ev)["evidence"], {"verify_card_ids": ["t_ok"]})
        for sha in (" " + "a" * 40, "g" * 40, None, 40):
            self.assertNotIn("head_sha", self._row(evidence={**self.EV, "head_sha": sha})["evidence"], sha)
        for actor in ("worker", "orchestrator", "CLI", "", None, ["cli"]):
            self.assertIsNone(self._row(actor=actor)["actor"], actor)
        for why in ("see /srv/private/notes.md", "~/x", r"C:\x", "a\x00b", "   ", "x" * 501, "see holdout/s1.md", None, 5):
            self.assertIsNone(self._row(why=why)["why"], why)
        self.assertEqual(self._row(why="x" * 500)["why"], "x" * 500)
        self.assertEqual(self._row(evidence="not a mapping")["evidence"], {})

    def test_actor_and_why_stay_private_on_every_other_decision(self):
        from factonio.metrics.workstream_summary import public_governing_row

        for decision in ("land_change", "verify_panel_consensus", "countersign", "Countersign_Rejection"):
            out = public_governing_row({"decision": decision, "actor": "cli", "why": "ok", "evidence": self.EV})
            self.assertFalse({"actor", "why"} & set(out), decision)
            self.assertNotIn("head_sha", out["evidence"], decision)


class TestMechanicalVerifyHistoricalReceipts(unittest.TestCase):
    """Pre-rename `trail.db` receipts and live snapshots read exactly like canonical ones (fail closed)."""

    @staticmethod
    def _legacy(receipt: dict[str, Any]) -> dict[str, Any]:
        return {("local_layer_a" if k == "mechanical_checks" else k): v for k, v in receipt.items()}

    def test_receipt_validation_blocking_and_fast_path_have_zero_drift(self):
        from factonio.verification import formal as fv
        from tests._mechanical_verify import MECHANICAL_CHECKS, SHA, _receipt

        kw = {"target_mode": "pr", "head_sha": SHA, "pr_number": 7, "base_branch": "main"}
        failing = {**MECHANICAL_CHECKS, "read_only_probes_ok": False, "scripts_ok": False, "status": "fail"}
        for receipt in (_receipt(), _receipt(scenarios=[]), _receipt(mechanical_checks=failing),
                        _receipt(harness_present=False, mechanical_checks={"status": "skipped", "ran": False})):
            legacy = self._legacy(receipt)
            self.assertNotIn("mechanical_checks", legacy)
            self.assertEqual(fv.validate_mechanical_verify_receipt(legacy, **kw),
                             fv.validate_mechanical_verify_receipt(receipt, **kw))
            self.assertEqual(fv.mechanical_verify_blocking_reasons(legacy), fv.mechanical_verify_blocking_reasons(receipt))
            self.assertEqual(fv.derive_fast_path_from_receipt(legacy, rigor="standard"),
                             fv.derive_fast_path_from_receipt(receipt, rigor="standard"))
        self.assertTrue(fv.validate_mechanical_verify_receipt(self._legacy(_receipt()), **kw)[0])
        mixed = {**_receipt(), "mechanical_checks": None, "local_layer_a": dict(MECHANICAL_CHECKS)}
        ok, errors = fv.validate_mechanical_verify_receipt(mixed, **kw)
        self.assertFalse(ok)
        self.assertIn("local Mechanical Checks status is None", errors)
        timed = self._legacy(_receipt(mechanical_checks={**MECHANICAL_CHECKS, "duration_s": 1.0}))
        timed["local_layer_a"]["duration_s"] = -1
        ok, errors = fv.validate_mechanical_verify_receipt(timed, **kw)
        self.assertFalse(ok)
        self.assertIn("local_layer_a duration_s must be a finite non-negative number", errors)
        canonical_timed = {**_receipt(), "mechanical_checks": {**MECHANICAL_CHECKS, "duration_s": -1}}
        self.assertIn("mechanical_checks duration_s must be a finite non-negative number",
                      fv.validate_mechanical_verify_receipt(canonical_timed, **kw)[1])
        self.assertNotIn("local_layer_a", fv.build_mechanical_verify_evidence(
            target_mode="pr", repo="a/b", head_sha=SHA, pr_number=1, ci_gate=_receipt()["ci_gate"]))

    def test_reused_legacy_receipts_are_canonicalized(self):
        from factonio.orchestrator.mechanical_verify import canonical_receipt

        self.assertEqual(canonical_receipt({"local_layer_a": {"ok": True}, "x": 1}), {"mechanical_checks": {"ok": True}, "x": 1})
        self.assertEqual(canonical_receipt({"mechanical_checks": None, "local_layer_a": {"ok": True}}),
                         {"mechanical_checks": None})
        self.assertEqual(canonical_receipt({"x": 1}), {"x": 1})
        for bad in (None, [], "receipt"):
            self.assertEqual(canonical_receipt(bad), {})

    def test_reuse_validates_the_raw_row_including_a_stray_legacy_block(self):
        from factonio.orchestrator import mechanical_verify as mv
        from tests._mechanical_verify import MECHANICAL_CHECKS, SHA, _receipt

        t = {"workstream": "t1", "slug": "acme-sample", "target_mode": "pr", "head_sha": SHA, "pr": 7, "branch": None,
             "base_branch": "main", "unit": None, "ci_required": False}
        clean = {**_receipt(), "unit": None}
        tainted = {**clean, "local_layer_a": {**MECHANICAL_CHECKS, "note": "holdout/a.py"}}
        for ev, ci, reused in ((clean, None, True), (tainted, None, False), (tainted, {"status": "pass"}, False)):
            with mock.patch.object(mv, "find_mechanical_verify_receipt", return_value={"id": "d_1", "evidence": ev}):
                got = mv.mv_reuse(t, ci)
            self.assertEqual(got is not None, reused, (ev is tainted, ci))
        kw = {"target_mode": "pr", "head_sha": SHA, "pr_number": 7, "base_branch": "main"}
        self.assertFalse(mv.validate_mechanical_verify_receipt(tainted, **kw)[0])

    def test_reuse_reevaluates_a_historical_cqs_ok_receipt_with_live_ci(self):
        from factonio.orchestrator import mechanical_verify as mv
        from tests._mechanical_verify import MECHANICAL_CHECKS, SHA, _receipt

        t = {"workstream": "t1", "slug": "acme-sample", "full_repo": "acme/sample", "target_mode": "pr", "head_sha": SHA,
             "pr": 7, "branch": None, "base_branch": "main", "unit": None, "ci_required": True, "local": False}
        ci = {"policy": "always", "required": True, "status": "pass", "ok": True, "checks_passed": 3,
              "checks_failed": 0, "checks_pending": 0, "reasons": []}
        base = {k: v for k, v in MECHANICAL_CHECKS.items() if k != "read_only_probes_ok"}
        cases = (({"cqs_ok": True}, True), ({"cqs_ok": False}, False), ({"cqs_ok": 1}, False),
                 ({"cqs_ok": "true"}, False), ({"cqs_ok": None}, False),
                 ({"read_only_probes_ok": True, "cqs_ok": False}, False))
        for flags, passes in cases:
            row = {**_receipt(), "unit": None}
            row["mechanical_checks"] = {**base, **flags}
            for stored in (row, self._legacy(row)):
                with mock.patch.object(mv, "find_mechanical_verify_receipt", return_value={"id": "d_1", "evidence": stored}):
                    got = mv.mv_reuse(t, ci)
                if not passes:
                    self.assertTrue(got is None or got[1]["status"] == "fail", flags)
                    continue
                self.assertIsNotNone(got, flags)
                decision_id, receipt, fresh = got or ("missing", {}, False)
                self.assertEqual((decision_id, fresh, receipt["status"]), ("", True, "pass"), flags)
                self.assertIs(receipt["mechanical_checks"]["read_only_probes_ok"], True)
                self.assertNotIn("cqs_ok", receipt["mechanical_checks"])
        for flags, passes in cases:
            got = mv.mv_receipt(t, ci, {"harness_present": True, "mechanical_checks": {**base, **flags}})
            self.assertEqual(got["status"] == "pass", passes, flags)
            self.assertEqual(got["mechanical_checks"]["read_only_probes_ok"], "read_only_probes_ok" in flags or passes)
            self.assertNotIn("cqs_ok", got["mechanical_checks"])

    def test_legacy_live_snapshot_check_groups_normalize_identically(self):
        from factonio.trail.live_progress import new_live_snapshot, normalize_live_snapshot, set_check_group

        snap = new_live_snapshot(workstream="t1", repo="acme-sample", repo_slug="acme-sample", target_mode="pr",
                                 pr_number=7, branch=None, base_branch="main", head_sha="a" * 40, ci_policy="auto",
                                 ci_required=False, writer_pid=os.getpid(), now_iso="2026-01-01T00:00:00Z")
        snap = set_check_group(snap, "harness", "running", "2026-01-01T00:00:01Z")
        legacy = {("pillars" if k == "check_groups" else k): v for k, v in snap.items()}
        self.assertEqual(normalize_live_snapshot(legacy), normalize_live_snapshot(snap))
        self.assertIsNotNone(normalize_live_snapshot(legacy))
        self.assertIsNone(normalize_live_snapshot({**legacy, "check_groups": None}))

    def test_local_status_accepts_legacy_spawn_rows(self):
        target = {"branch": "f", "base_branch": "main", "head_sha": "a" * 40}
        receipt = {"ran": True, "ok": True, "hooks_ok": True}
        standard = [{"task_id": "d1", "phase": "verify-code"}]
        cases = (({"blackbox_mode": "layer_a_deterministic", "layer_a_receipt": receipt}, "pass"),
                 ({"blackbox_mode": "layer_a_deterministic", "layer_a_receipt": {**receipt, "hooks_ok": False}}, "failed"),
                 ({"blackbox_mode": "mechanical_only", "mechanical_checks_receipt": None, "layer_a_receipt": receipt},
                  "failed"),
                 ({"blackbox_mode": "layer_a_and_b", "layer_a_receipt": receipt}, "none"))
        for extra, want in cases:
            row = {"decision": "spawn_verify", "evidence": {"verify_code_task_id": "d1", **target, **extra}}
            with mock.patch.object(verification, "query_decisions_by_name_safe", return_value=[row]):
                self.assertEqual(verification._mechanical_only_status(
                    standard, branch="f", base_branch="main", sha="a" * 40, workstream="t", trail_db=None), want, extra)


def _freeze_v2_store(db: Path) -> None:
    """Rewrite a fresh store into the exact schema-v2 shape: legacy `metric_snapshots` KPI column names."""
    from factonio.trail.store import SNAPSHOT_LEGACY_COLUMNS

    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
        for legacy, canonical in SNAPSHOT_LEGACY_COLUMNS.items():
            conn.execute(f"ALTER TABLE metric_snapshots RENAME COLUMN {canonical} TO {legacy}")
        conn.execute("UPDATE schema_meta SET value = '2' WHERE key = 'schema_version'")
        conn.commit()


class TestTrailSchemaV3(unittest.TestCase):
    """A frozen schema-v2 `trail.db` reads under canonical keys without mutation, then upgrades to v3 in place."""

    METRICS = {"cards_total": 4,
               "phases": {"build": {"median_seconds": 30.0}, "verify-code": {"median_seconds": 10.0},
                          "verify-behavior": {"median_seconds": 20.0}},
               "verification": {"code": {"pass": 3, "reject": 1, "inconclusive": 0, "pass_rate": 0.75},
                                "behavior": {"pass": 2, "reject": 0, "inconclusive": 1, "pass_rate": 0.667}},
               "rework": {"avg_runs_per_build_card": 1.5}}
    EXPECTED = {"code_pass": 3, "code_reject": 1, "code_pass_rate": 0.75, "behavior_pass": 2,
                "behavior_inconclusive": 1, "avg_runs_per_build_card": 1.5, "median_build_s": 30.0,
                "median_verify_code_s": 10.0, "median_verify_behavior_s": 20.0}

    @staticmethod
    def _columns(db: Path) -> list[str]:
        with contextlib.closing(sqlite3.connect(str(db))) as conn:
            return [str(r[1]) for r in conn.execute("PRAGMA table_info(metric_snapshots)")]

    def _check(self, rows: list[dict[str, Any]]) -> None:
        self.assertEqual(len(rows), 1)
        self.assertEqual({k: rows[0][k] for k in self.EXPECTED}, self.EXPECTED)
        for legacy in ("diff_pass", "blackbox_pass_rate", "avg_runs_per_implement_card", "median_implement_s"):
            self.assertNotIn(legacy, rows[0])

    def test_v2_store_reads_canonical_read_only_then_upgrades_idempotently(self):
        from factonio import trail
        from factonio.trail.store import SNAPSHOT_LEGACY_COLUMNS

        with isolated_hermes_home(stores=True) as home:
            db = init_trail_store(home / "trail.db")
            trail.record_metric_snapshot(self.METRICS, source="cli", db_path=db)
            _freeze_v2_store(db)
            before = (db.read_bytes(), self._columns(db))
            self.assertTrue(set(SNAPSHOT_LEGACY_COLUMNS) <= set(before[1]))
            self._check(trail.query_metric_snapshots(db_path=db))
            latest = trail.summarize_metric_snapshots(db_path=db)["latest"]
            self.assertEqual({k: latest[k] for k in self.EXPECTED}, self.EXPECTED)
            self.assertEqual((db.read_bytes(), self._columns(db)), before)

            trail.log_decision("note", phase="build", why="upgrade", db_path=db)
            cols = self._columns(db)
            self.assertTrue(set(SNAPSHOT_LEGACY_COLUMNS.values()) <= set(cols))
            self.assertFalse(set(SNAPSHOT_LEGACY_COLUMNS) & set(cols))
            with contextlib.closing(sqlite3.connect(str(db))) as conn:
                version = conn.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()[0]
                self.assertEqual(version, "5")
                for stmt in ("UPDATE metric_snapshots SET cards_total = 0", "DELETE FROM metric_snapshots"):
                    with self.subTest(stmt=stmt), self.assertRaises(sqlite3.DatabaseError):
                        conn.execute(stmt)
            self._check(trail.query_metric_snapshots(db_path=db))
            trail.log_decision("note2", phase="build", why="again", db_path=db)
            self.assertEqual(self._columns(db), cols)
            trail.record_metric_snapshot(self.METRICS, source="cli", db_path=db)
            self.assertEqual(len(trail.query_metric_snapshots(db_path=db)), 2)


class TestWorkstreamModeCanonical(unittest.TestCase):
    """Workstream Mode is written as canonical ``mode``; historical ``evidence.kind`` rows still read."""

    def test_trail_reads_historical_kind_and_fails_closed_on_malformed_mode(self):
        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            db = init_trail_store(home / "trail.db")
            rows = {"old": {"kind": " Bug "}, "new": {"mode": "perf"}, "both": {"mode": "quick", "kind": "bug"},
                    "inv": {"kind": "investigate"}, "bogus": {"mode": "chaos", "kind": "bug"},
                    "null": {"mode": None, "kind": "bug"}, "blank": {"mode": "", "kind": "bug"},
                    "num": {"mode": 3, "kind": "bug"}, "list": {"mode": ["bug"], "kind": "bug"}, "none": {}}
            for workstream, evidence in rows.items():
                trail.log_decision("start_workstream", workstream=workstream, evidence=evidence, db_path=db)
            before = db.read_bytes()
            got = trail.workstream_modes_from_trail(list(rows), db_path=db)
            self.assertEqual(got, {"old": {"mode": "bug", "read_only": False}, "new": {"mode": "perf", "read_only": False},
                                   "both": {"mode": "quick", "read_only": False},
                                   "inv": {"mode": "investigate", "read_only": True}})
            self.assertEqual(db.read_bytes(), before)

    def test_start_writes_mode_and_cards_project_it_without_kind(self):
        from factonio import metrics, trail
        from factonio.orchestrator import start_workstream, workstream_closure_status

        with isolated_hermes_home(stores=True) as home:
            _register(home)
            res = start_workstream("acme/sample", "Speed it up", mode="perf", issue_number=4)
            self.assertEqual(res["mode"], "perf")
            self.assertNotIn("kind", res)
            row = trail.query_decisions(workstream=res["workstream"])[0]
            self.assertEqual(row["evidence"]["mode"], "perf")
            self.assertNotIn("kind", row["evidence"])
            closure = workstream_closure_status(res["workstream"])
            self.assertEqual(closure["mode"], "perf")
            self.assertNotIn("kind", closure)
            with self.assertRaises(TypeError):
                start_workstream("acme/sample", "x", kind="bug")  # type: ignore[call-arg]  # retired keyword
            trail.log_decision("start_workstream", workstream="acme-legacy", evidence={"kind": "investigate"})
            data = metrics.thread_cards(home / "kanban.db", workstream=res["workstream"])
            card = data["cards"][0]
            self.assertEqual(card["workstream_mode"], "perf")
            self.assertNotIn("workstream_kind", card)
            self.assertEqual(data["workstreams"][res["workstream"]]["mode"], "perf")
            self.assertNotIn("kind", data["workstreams"][res["workstream"]])
            legacy = metrics.thread_cards(home / "kanban.db", workstream="acme-legacy")["workstreams"]["acme-legacy"]
            self.assertEqual((legacy["mode"], legacy["read_only"]), ("investigate", True))


class TestReadOnlyProbesCleanRename(unittest.TestCase):
    """`CQS` -> Read-Only Probes is a clean breaking rename: no module shim, parameter, CLI flag or tool field."""

    def test_retired_cqs_surfaces_are_gone(self):
        from factonio.entrypoints import agent_tools
        from factonio import harness
        from factonio.harness import check_harness
        from tests._harness_fixtures import harness_cli

        self.assertIsNone(importlib.util.find_spec("factonio.harness.cqs"))
        self.assertFalse(hasattr(harness, "run_cqs_checks"))
        self.assertIn("run_read_only_probes", harness.__all__)
        with self.assertRaises(TypeError):
            check_harness(".", run_cqs=True)  # type: ignore[call-arg]  # the retired keyword must be rejected
        with isolated_hermes_home(stores=True):
            code, _, err = harness_cli()("harness", "check", ".", "--run-cqs")
        self.assertEqual(code, 2)
        self.assertIn("--run-cqs", err)
        props = {s.name: s for s in agent_tools.TOOL_SPECS}["factonio_bootstrap_verify"].parameters["properties"]
        self.assertIn("run_read_only_probes", props)
        self.assertNotIn("run_cqs", props)
        with isolated_hermes_home(stores=True), mock.patch.object(agent_tools, "check_harness") as check:
            tools = _tools()
            for value in (True, False, None):
                got = _call(tools, "factonio_bootstrap_verify", {"action": "check", "repo": ".", "run_cqs": value})
                self.assertEqual(got, {"ok": False, "error": "run_cqs was renamed to run_read_only_probes; "
                                                             "pass run_read_only_probes instead"})
            check.assert_not_called()


def _freeze_v4_store(db: Path) -> None:
    """Rewrite a fresh store into the exact schema-v4 shape: no `decision_idempotency` table."""
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("DROP TABLE decision_idempotency")
        conn.execute("UPDATE schema_meta SET value = '4' WHERE key = 'schema_version'")
        conn.commit()


def _freeze_pre_v4_store(db: Path, version: str) -> None:
    """Rewrite a fresh store into the exact pre-v4 shape: the `tenant` Workstream column and index (v1: no snapshots)."""
    _freeze_v4_store(db)
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        for table in ("decisions", "metric_snapshots"):
            conn.execute(f"DROP INDEX idx_{table}_workstream_ts")
            conn.execute(f"ALTER TABLE {table} RENAME COLUMN workstream TO tenant")
            conn.execute(f"CREATE INDEX idx_{table}_tenant_ts ON {table}(tenant, ts)")
        if version == "1":
            conn.execute("DROP TABLE metric_snapshots")
        conn.execute("UPDATE schema_meta SET value = ? WHERE key = 'schema_version'", (version,))
        conn.commit()


class TestTrailSchemaV4(unittest.TestCase):
    """Pre-v4 stores read under canonical `workstream` keys and filters without mutation, then migrate atomically."""

    @staticmethod
    def _seed(db: Path) -> None:
        from factonio import trail

        trail.log_decision("start_workstream", workstream="ws-a", repo_slug="acme-api", phase="define",
                           evidence={"mode": "bug"}, why="gateway flake", db_path=init_trail_store(db))
        trail.log_decision("note", workstream="ws-b", repo_slug="acme-api", phase="build", why="gateway retry",
                           result="blocked", db_path=db)
        trail.record_metric_snapshot({"cards_total": 2}, source="cli", workstream="ws-a", db_path=db)

    @staticmethod
    def _schema(db: Path) -> dict[str, Any]:
        with contextlib.closing(sqlite3.connect(str(db))) as conn:
            tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
            return {
                "version": conn.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()[0],
                "columns": {t: [str(r[1]) for r in conn.execute(f"PRAGMA table_info({t})")] for t in tables},
                "objects": sorted(r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type IN ('index', 'trigger') AND sql IS NOT NULL")),
                "decisions": [tuple(r) for r in conn.execute("SELECT * FROM decisions ORDER BY rowid")],
            }

    def _assert_canonical_reads(self, db: Path, version: str) -> None:
        from factonio import trail

        rows = trail.query_decisions(workstream="ws-a", db_path=db)
        self.assertEqual([(r["decision"], r["workstream"]) for r in rows], [("start_workstream", "ws-a")])
        self.assertNotIn("tenant", rows[0])
        payload = trail.trail_payload(workstream="ws-b", db_path=db)
        self.assertEqual((payload["filters"]["workstream"], payload["summary"]["by_workstream"]), ("ws-b", {"ws-b": 1}))
        self.assertEqual(trail.summarize_trail(repo="acme-api", db_path=db)["by_workstream"], {"ws-a": 1, "ws-b": 1})
        self.assertEqual(trail.workstream_modes_from_trail(["ws-a"], db_path=db)["ws-a"]["mode"], "bug")
        self.assertEqual(trail.workstream_repos_from_trail(["ws-a", "ws-b"], db_path=db), {"ws-a": "acme-api"})
        # `None` would mean the governing read failed on the pre-v4 `tenant` column (trail unknown).
        self.assertEqual(trail.governing_decisions_from_trail(["ws-a", "ws-b"], db_path=db), {"ws-a": [], "ws-b": []})
        recall = trail.recall_decisions(repo="acme-api", query="gateway", exclude_workstream="ws-a", db_path=db)
        self.assertEqual((recall["filters"]["exclude_workstream"], [i["workstream"] for i in recall["items"]]),
                         ("ws-a", ["ws-b"]))
        audit = trail.audit_trail_evidence(workstream="ws-b", db_path=db)
        self.assertTrue(audit["ok"])
        self.assertEqual(audit["filters"]["workstream"], "ws-b")
        snapshots = trail.query_metric_snapshots(workstream="ws-a", db_path=db)
        self.assertEqual([s["workstream"] for s in snapshots], [] if version == "1" else ["ws-a"])
        history = trail.metrics_history_payload(workstream="ws-a", db_path=db)
        self.assertEqual(history["summary"]["by_workstream"], {} if version == "1" else {"ws-a": 1})

    def test_pre_v4_stores_read_canonically_read_only_then_migrate_once(self):
        from factonio import trail

        for version in ("1", "2", "3"):
            with self.subTest(version=version), isolated_hermes_home(stores=True) as home:
                db = home / "trail.db"
                self._seed(db)
                if version == "2":
                    _freeze_v2_store(db)
                _freeze_pre_v4_store(db, version)
                before = (db.read_bytes(), self._schema(db))
                self._assert_canonical_reads(db, version)
                self.assertEqual((db.read_bytes(), self._schema(db)), before, "read-only queries never migrate")

                trail.log_decision("after", workstream="ws-c", db_path=db)
                after = self._schema(db)
                self.assertEqual(after["version"], "5")
                self.assertEqual(after["decisions"][:2], before[1]["decisions"])
                self.assertEqual(after["columns"]["decision_idempotency"],
                                 ["key_hash", "request_hash", "decision_id", "created_at"])
                for table in ("decisions", "metric_snapshots"):
                    self.assertIn("workstream", after["columns"][table])
                    self.assertNotIn("tenant", after["columns"][table])
                    self.assertIn(f"idx_{table}_workstream_ts", after["objects"])
                    self.assertNotIn(f"idx_{table}_tenant_ts", after["objects"])
                    self.assertIn(f"trg_{table}_no_update", after["objects"])
                self._assert_canonical_reads(db, version)
                with contextlib.closing(sqlite3.connect(str(db))) as conn:
                    for stmt in ("UPDATE decisions SET why = 'x'", "DELETE FROM decisions"):
                        with self.assertRaises(sqlite3.DatabaseError):
                            conn.execute(stmt)
                trail.log_decision("again", workstream="ws-c", db_path=db)
                self.assertEqual({k: v for k, v in self._schema(db).items() if k != "decisions"},
                                 {k: v for k, v in after.items() if k != "decisions"})

    def test_v4_store_reads_read_only_then_migrates_to_v5_once(self):
        from factonio import trail

        with isolated_hermes_home(stores=True) as home:
            db = init_trail_store(home / "trail.db")
            self._seed(db)
            _freeze_v4_store(db)
            before = (db.read_bytes(), self._schema(db))
            self.assertNotIn("decision_idempotency", before[1]["columns"])
            self._assert_canonical_reads(db, "4")
            self.assertEqual((db.read_bytes(), self._schema(db)), before, "read-only queries never migrate")

            row, replayed = trail.log_decision_idempotent("after", workstream="ws-c", idempotency_key="k-1", db_path=db)
            after = self._schema(db)
            self.assertEqual((after["version"], replayed), ("5", False))
            self.assertEqual(after["decisions"][:2], before[1]["decisions"])
            self.assertLessEqual({"idx_decision_idempotency_decision", "trg_decision_idempotency_no_update",
                                  "trg_decision_idempotency_no_delete"}, set(after["objects"]))
            again = trail.log_decision_idempotent("after", workstream="ws-c", idempotency_key="k-1", db_path=db)
            self.assertEqual((again[0]["id"], again[1]), (row["id"], True))
            self.assertEqual(self._schema(db), after)
            self._assert_canonical_reads(db, "4")

    def test_failed_migration_rolls_back_every_rename(self):
        from factonio import trail
        from factonio.trail import store

        real = store._rename_legacy_workstream_columns

        def crash(conn: sqlite3.Connection) -> None:
            real(conn)
            raise sqlite3.OperationalError("disk I/O error")

        with isolated_hermes_home(stores=True) as home:
            db = init_trail_store(home / "trail.db")
            self._seed(db)
            _freeze_pre_v4_store(db, "3")
            before = self._schema(db)
            with mock.patch.object(store, "_rename_legacy_workstream_columns", side_effect=crash):
                with self.assertRaises(sqlite3.OperationalError):
                    trail.log_decision("crash", workstream="ws-c", db_path=db)
            self.assertEqual(self._schema(db), before)
            trail.log_decision("retry", workstream="ws-c", db_path=db)
            self.assertEqual(self._schema(db)["version"], "5")
            self.assertEqual(len(trail.query_decisions(db_path=db)), 3)


class TestRetiredTenantInputs(unittest.TestCase):
    """`tenant` / `--tenant` are retired on every Factonio-owned input surface: they fail closed, never alias."""

    def test_cli_rejects_tenant_flag(self):
        with isolated_hermes_home(stores=True):
            run = _Cli()
            for argv in (("trail", "--tenant", "ws-a"), ("status", "--tenant", "ws-a"),
                         ("metrics", "--tenant", "ws-a"), ("trail", "--workstream", "ws-a", "--tenant", "ws-a")):
                with self.subTest(argv=argv):
                    code, _, err = run(*argv)
                    self.assertEqual(code, 2)
                    self.assertIn("--tenant", err)
            code, _, _ = run("trail", "--workstream", "ws-a")
            self.assertEqual(code, 0)

    def test_agent_tools_reject_tenant_without_side_effects(self):
        from factonio import trail

        error = {"ok": False, "error": "tenant is no longer accepted: pass workstream."}
        with isolated_hermes_home(fresh=True) as home:
            tools = _tools()
            for name, args in (("factonio_log_decision", {"decision": "note", "why": "w"}),
                               ("factonio_status", {}), ("factonio_evaluate_arena", {})):
                for legacy in ({"tenant": "ws-a"}, {"tenant": None}, {"tenant": "ws-a", "workstream": "ws-a"}):
                    with self.subTest(tool=name, legacy=legacy):
                        self.assertEqual(_call(tools, name, {**args, **legacy}), error)
            self.assertFalse((home / "plugin-data" / "factonio" / "trail.db").exists())
            init_trail_store()  # a fresh install: Workstream start is the only creator of trail.db
            self.assertTrue(_call(tools, "factonio_log_decision", {"decision": "note", "why": "w",
                                                                   "workstream": "ws-a"})["ok"])
            self.assertEqual([r["workstream"] for r in trail.query_decisions()], ["ws-a"])

    def test_http_rejects_tenant_query_and_body_keys(self):
        from tests.test_trail import _api_client

        with isolated_hermes_home(fresh=True) as home:
            client = _api_client("factonio_retired_tenant_api")
            for route in ("/cards", "/trail", "/trail/audit", "/metrics", "/metrics/history"):
                for query in ("?tenant=ws-a", "?tenant=", "?workstream=ws-a&tenant=ws-a"):
                    with self.subTest(route=route, query=query):
                        res = client.get(f"/api/plugins/factonio{route}{query}")
                        self.assertEqual(res.status_code, 422)
                        self.assertEqual(res.json()["detail"],
                                         "Query parameter 'tenant' is no longer accepted: pass 'workstream'.")
                self.assertEqual(client.get(f"/api/plugins/factonio{route}?workstream=ws-a").status_code, 200)
            for route, body in (("/trail/decisions", {"decision": "note", "why": "w", "confirmed": True}),
                                ("/publish-change", {"repo": "acme/sample", "branch": "b"}),
                                ("/land-change", {"repo": "acme/sample", "pr_number": 1}),
                                ("/panels/evaluate", {}), ("/arenas/evaluate", {})):
                with self.subTest(route=route):
                    res = client.post(f"/api/plugins/factonio{route}", json={**body, "tenant": "ws-a"})
                    self.assertEqual(res.status_code, 422)
                    self.assertIn("tenant", str(res.json()["detail"]))
            self.assertFalse((home / "plugin-data" / "factonio" / "trail.db").exists())

    # Explicit read-only compatibility helpers fold a pre-rename gateway's wire keys onto the canonical ones.
    DESKTOP_COMPAT_HELPERS = re.compile(r"\b(?:canonicalField|withCanonicalKey|canonicalParam|routeQueryParam)\([^()\n]*\)")
    _SOURCE_SKIP = {"tests", "node_modules", "__pycache__", "desktop", "templates"}
    def _desktop_retired_hits(self, text: str) -> list[str]:
        from tests.test_plugin_registration import track4_retired_hits

        return track4_retired_hits(text, exempt_span=self.DESKTOP_COMPAT_HELPERS)

    def test_python_modules_and_desktop_source_have_no_track4_retired_spellings(self):
        from tests.test_plugin_registration import track4_retired_hits

        python = [p for p in sorted(PLUGIN_ROOT.rglob("*.py"))
                  if not any(part in self._SOURCE_SKIP or part.startswith(".")
                             for part in p.relative_to(PLUGIN_ROOT).parts)]
        desktop = [p for p in sorted((PLUGIN_ROOT / "src/desktop").rglob("*.ts*")) if ".test." not in p.name]
        self.assertTrue({"store_kanban.py", "commands.py", "agent_tools.py", "plugin_api.py", "eval_skills.py"}
                        <= {p.name for p in python})
        self.assertGreater(len(desktop), 40)
        for path in python:
            with self.subTest(source=path.relative_to(PLUGIN_ROOT).as_posix()):
                self.assertEqual(track4_retired_hits(path.read_text(encoding="utf-8")), [])
        for path in desktop:
            with self.subTest(source=path.relative_to(PLUGIN_ROOT).as_posix()):
                self.assertEqual(self._desktop_retired_hits(path.read_text(encoding="utf-8")), [])

    def test_desktop_retired_guard_rejects_new_identifiers_and_prose(self):
        old_line = "  return bad ? 'Workstream must be a tenant slug (letters, digits, . _ -).' : null\n"
        new_line = "  return bad ? 'Workstream must be a Workstream slug (letters, digits, . _ -).' : null\n"
        for text, hits in (('const label = "Workstream tenant";\n', 1),
                           ('const error = "Invalid tenant slug";\n', 1),
                           ('const label = "Workstream kind";\n', 1),
                           ('const label = "Workstream kind";\n' + old_line, 2),
                           ("<div data-tenant={ws}>\n", 1),
                           (old_line + old_line, 2),
                           ("const by = canonicalField(s, 'by_workstream', 'by_tenant'); "
                            'const label = "Workstream tenant";\n', 1),
                           ("const k = canonicalField(s, 'mode', 'kind'); const t = by_tenant\n", 1),
                           ("const k = canonicalField(s, f('x'), 'by_tenant')\n", 1),
                           ("const by = canonicalField(s, 'by_workstream', 'by_tenant')\n", 0)):
            with self.subTest(text=text):
                self.assertEqual(len(self._desktop_retired_hits(text)), hits)
        # No per-file exemption: the old copy is reported in every non-test Desktop source, api/v2.ts included.
        desktop = {p.relative_to(PLUGIN_ROOT).as_posix(): p.read_text(encoding="utf-8")
                   for p in sorted((PLUGIN_ROOT / "src/desktop").rglob("*.ts*")) if ".test." not in p.name}
        self.assertIn("src/desktop/api/v2.ts", desktop)
        for rel, source in desktop.items():
            with self.subTest(source=rel):
                self.assertEqual(len(self._desktop_retired_hits(source + old_line)), 1)
                self.assertEqual(self._desktop_retired_hits(source + new_line), [])

if __name__ == "__main__":
    unittest.main()
