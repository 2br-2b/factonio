"""Specialist reviewer contract (#471 Unit 1): policy validation, digests, model resolution, Card identity and the
read-only `hermes factonio specialists list`, plus the audit that no built-in reader counts a specialist Card."""

from __future__ import annotations

import contextlib
from contextlib import closing
import copy
import hashlib
import io
import json
import sys
import unittest
import unittest.mock
from typing import Any

from tests._env import PLUGIN_ROOT, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.config.config import specialists as sp  # noqa: E402

CODE_MODEL = {"provider": "openrouter", "model": "anthropic/claude-sonnet-4-5", "reasoning_effort": "high",
              "source": "repo:acme-svc.models.verify_code"}
SHA = "c" * 40
DIGEST = "d" * 64
REV = "e" * 64


def reviewer(rid: Any = "sdk-compat", role: Any = "required", brief: Any = "Flag removed public methods.",
             model: Any = None, name: Any = "SDK compatibility") -> dict[str, Any]:
    return {"id": rid, "name": name, "role": role, "brief": brief, "model": model}


POLICY = [reviewer(), reviewer("maint", "advisory", "Flag duplicated code.", {"model": "gpt-5", "provider": "openai"},
                               "Maintainability")]


def _rev(policy: list[dict[str, Any]]) -> Any:
    return sp.required_policy_revision(sp.validate_policy(policy))


class TestPolicyValidation(unittest.TestCase):
    def test_valid_policy_normalizes_every_field(self):
        out = sp.validate_policy(POLICY)
        self.assertEqual(out[0], {"id": "sdk-compat", "name": "SDK compatibility", "role": "required",
                                  "brief": "Flag removed public methods.", "model": None})
        self.assertEqual(out[1]["model"], {"provider": "openai", "model": "gpt-5", "reasoning_effort": None})
        self.assertEqual(sp.validate_policy([]), [])
        multi = "Line one\n\tindented\nline three"
        self.assertEqual(sp.validate_policy([reviewer(brief=multi)])[0]["brief"], multi)
        for limit in ("a" * 40, "a" + "-" * 39):
            self.assertEqual(sp.validate_policy([reviewer(limit)])[0]["id"], limit)
        self.assertEqual(len(sp.validate_policy([reviewer(f"r{i}") for i in range(8)])), 8)
        self.assertEqual(sp.validate_policy([reviewer(brief="x" * 8000, name="n" * 80)])[0]["name"], "n" * 80)

    def test_invalid_input_is_refused_naming_the_field_never_the_value(self):
        secret = "sk-SECRET-123"
        cases: dict[str, Any] = {
            "not a list": {"id": "x"}, "string": "sdk-compat", "null": None,
            "too many": [reviewer(f"r{i}") for i in range(9)],
            "entry not object": ["sdk-compat"],
            "duplicate id": [reviewer(), reviewer(role="advisory")],
            "unknown field": [{**reviewer(), "command": "rm -rf /"}],
            "upper id": [reviewer("SDK")], "digit id": [reviewer("1sdk")], "long id": [reviewer("a" * 41)],
            "space id": [reviewer("sdk compat")], "empty id": [reviewer("")], "int id": [reviewer(7)],
            "trailing newline id": [reviewer("sdk\n")], "holdout id": [reviewer("holdout")],
            "role": [reviewer(role="optional")], "role case": [reviewer(role="Required")], "role none": [reviewer(role=None)],
            "empty brief": [reviewer(brief="")], "blank brief": [reviewer(brief=" \n\t ")],
            "long brief": [reviewer(brief="x" * 8001)], "brief bytes": [reviewer(brief=b"x")],
            "brief NUL": [reviewer(brief="ok\x00" + secret)], "brief CR": [reviewer(brief="a\rb")],
            "brief ESC": [reviewer(brief="a\x1b[31m")], "brief LS": [reviewer(brief="a\u2028b")],
            "brief holdout": [reviewer(brief="Read runs/x/holdout/s1.md first")],
            "empty name": [reviewer(name="")], "multiline name": [reviewer(name="a\nb")],
            "long name": [reviewer(name="n" * 81)], "padded name": [reviewer(name=" SDK ")],
            "model string": [reviewer(model="gpt-5")], "model list": [reviewer(model=["gpt-5"])],
            "model without model": [reviewer(model={"provider": "openai"})],
            "model blank": [reviewer(model={"model": " "})], "model space": [reviewer(model={"model": "gpt 5"})],
            "model backtick": [reviewer(model={"model": "gpt`5"})], "model int": [reviewer(model={"model": 5})],
            "model unknown key": [reviewer(model={"model": "m", "temperature": 2})],
            "model effort": [reviewer(model={"model": "m", "reasoning_effort": "extreme"})],
            "model effort case": [reviewer(model={"model": "m", "reasoning_effort": "HIGH"})],
            "provider space": [reviewer(model={"model": "m", "provider": "open ai"})],
            "provider empty": [reviewer(model={"model": "m", "provider": ""})],
            "secret value": [reviewer(role=secret)],
        }
        for label, raw in cases.items():
            with self.subTest(label=label):
                with self.assertRaises(ValueError) as cm:
                    sp.validate_policy(raw)
                self.assertNotIn(secret, str(cm.exception))
                self.assertIn("specialist_reviewers", str(cm.exception))

    def test_validation_never_mutates_its_input(self):
        raw = copy.deepcopy(POLICY)
        sp.validate_policy(raw)
        self.assertEqual(raw, POLICY)


class TestDigests(unittest.TestCase):
    def test_brief_digest_is_sha256_of_utf8_bytes(self):
        self.assertEqual(sp.brief_sha256("Flag é"), hashlib.sha256("Flag é".encode("utf-8")).hexdigest())

    def test_required_revision_is_the_documented_canonical_json(self):
        payload = {"v": 1, "required": [{"id": "sdk-compat", "brief_sha256": sp.brief_sha256(POLICY[0]["brief"]),
                                         "model": None}]}
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        self.assertEqual(_rev(POLICY), hashlib.sha256(canonical.encode()).hexdigest())

    def test_no_required_reviewer_has_a_null_revision(self):
        self.assertIsNone(_rev([]))
        self.assertIsNone(_rev([POLICY[1]]))
        self.assertIsNone(_rev([reviewer(role="advisory")]))

    def test_advisory_and_name_edits_keep_the_revision(self):
        base = _rev(POLICY)
        edits = [
            [POLICY[0]],  # remove the advisory reviewer
            [*POLICY, reviewer("docs", "advisory", "Docs.")],  # add one
            [POLICY[0], {**POLICY[1], "brief": "Changed."}],
            [POLICY[0], {**POLICY[1], "model": None}],
            [{**POLICY[0], "name": "Renamed"}, POLICY[1]],
            [POLICY[1], POLICY[0]],  # order
        ]
        for edit in edits:
            with self.subTest(edit=edit):
                self.assertEqual(_rev(edit), base)

    def test_required_changes_move_the_revision(self):
        base = _rev(POLICY)
        edits = {
            "brief": [{**POLICY[0], "brief": "Flag renamed methods."}, POLICY[1]],
            "brief whitespace": [{**POLICY[0], "brief": POLICY[0]["brief"] + " "}, POLICY[1]],
            "model chosen": [{**POLICY[0], "model": {"model": "gpt-5"}}, POLICY[1]],
            "effort": [{**POLICY[0], "model": {"model": "gpt-5", "reasoning_effort": "low"}}],
            "add required": [*POLICY, reviewer("api", brief="API.")],
            "advisory re-roled": [POLICY[0], {**POLICY[1], "role": "required"}],
        }
        seen = {base}
        for label, edit in edits.items():
            with self.subTest(label=label):
                rev = _rev(edit)
                self.assertNotIn(rev, seen)
                seen.add(rev)
        self.assertEqual(_rev([{**POLICY[0], "model": {"model": "gpt-5"}}]),
                         _rev([{**POLICY[0], "model": {"model": "gpt-5", "provider": None}}]))
        self.assertNotEqual(_rev([{**POLICY[0], "model": {"model": "gpt-5"}}]),
                            _rev([{**POLICY[0], "model": {"model": "gpt-5", "provider": "openai"}}]))
        self.assertIsNone(_rev([{**POLICY[0], "role": "advisory"}, POLICY[1]]))  # removing the last required one

    def test_policy_digest_covers_the_whole_stored_value(self):
        digest = sp.policy_digest(POLICY)
        self.assertRegex(digest or "", r"^[0-9a-f]{64}$")
        self.assertEqual(sp.policy_digest(list(reversed(list(reversed(POLICY))))), digest)
        self.assertNotEqual(sp.policy_digest([{**POLICY[0], "name": "x"}, POLICY[1]]), digest)
        self.assertNotEqual(sp.policy_digest([POLICY[1], POLICY[0]]), digest)
        self.assertIsNone(sp.policy_digest([float("nan")]))
        self.assertIsNone(sp.policy_digest([object()]))


class TestModelResolutionAndView(unittest.TestCase):
    def test_inherit_runs_on_the_code_check_model_and_chosen_on_its_own(self):
        inherit, chosen = sp.validate_policy(POLICY)
        self.assertEqual(sp.model_selection(inherit), {"selection": "inherit"})
        self.assertEqual(sp.resolve_reviewer_model(inherit, CODE_MODEL), {
            "provider": "openrouter", "model": "anthropic/claude-sonnet-4-5", "reasoning_effort": "high",
            "source": "inherit:repo:acme-svc.models.verify_code"})
        self.assertEqual(sp.model_selection(chosen), {"selection": "chosen", "provider": "openai", "model": "gpt-5",
                                                      "reasoning_effort": None})
        self.assertEqual(sp.resolve_reviewer_model(chosen, CODE_MODEL), {
            "provider": "openai", "model": "gpt-5", "reasoning_effort": None, "source": "specialist:maint"})
        self.assertEqual(sp.resolve_reviewer_model(inherit, {})["source"], "inherit:unset")

    def test_view_reports_digests_and_reviewers(self):
        view = sp.specialist_policy_view(POLICY, CODE_MODEL)
        self.assertEqual(set(view), {"valid", "error", "policy_digest", "required_policy_revision", "reviewers"})
        self.assertEqual((view["valid"], view["error"]), (True, None))
        self.assertEqual(view["required_policy_revision"], _rev(POLICY))
        self.assertEqual([r["id"] for r in view["reviewers"]], ["sdk-compat", "maint"])
        self.assertEqual(set(view["reviewers"][0]), {"id", "name", "role", "brief", "brief_sha256", "model",
                                                     "resolved_model"})
        self.assertEqual(view["reviewers"][0]["brief_sha256"], sp.brief_sha256(POLICY[0]["brief"]))

    def test_empty_policy_and_invalid_policy_are_distinct(self):
        self.assertEqual(sp.specialist_policy_view([], CODE_MODEL), {
            "valid": True, "error": None, "policy_digest": sp.policy_digest([]), "required_policy_revision": None,
            "reviewers": []})
        bad = sp.specialist_policy_view([reviewer(role="optional")], CODE_MODEL)
        self.assertFalse(bad["valid"])
        self.assertIn("role", bad["error"])
        self.assertIsNone(bad["required_policy_revision"])
        self.assertEqual(bad["reviewers"], [])
        self.assertFalse(sp.specialist_policy_view(None, CODE_MODEL)["valid"])

    def test_stored_policy_reads_absent_as_empty_and_present_values_verbatim(self):
        self.assertEqual(sp.stored_policy(None), [])
        self.assertEqual(sp.stored_policy({"repo": "a/b"}), [])
        self.assertIsNone(sp.stored_policy({"specialist_reviewers": None}))
        self.assertEqual(sp.stored_policy({"specialist_reviewers": "x"}), "x")


class TestCardIdentity(unittest.TestCase):
    def test_skill_decides_the_phase_whatever_the_title_says(self):
        from factonio.verification.panel import classify_phase, classify_phase_from_card

        skills = '["factonio:verify-specialist"]'
        for title in ("[verify:code] acme#4", "[verify:behavior] black-box", "Behavior Check", "Code Check",
                      "[build] x", "[define] y", "[verify:diff] z", "black-box reviewer", ""):
            with self.subTest(title=title):
                self.assertEqual(classify_phase({"skills": skills, "title": title}), "verify-specialist")
        both = '["factonio:verify-code", "factonio:verify-specialist"]'
        self.assertEqual(classify_phase({"skills": both}), "verify-specialist")
        self.assertEqual(classify_phase_from_card({"phase": "verify_specialist"}), "verify-specialist")
        # Without the skill a title never yields the specialist phase (titles name the built-in checks only).
        self.assertEqual(classify_phase({"title": "[verify:specialist] black-box"}), "verify-behavior")
        self.assertEqual(classify_phase({"title": "Specialist review sdk"}), "other")

    def test_stamp_round_trips_and_rejects_forgery(self):
        from factonio.verification.panel_parts.stamps import parse_specialist_stamp, specialist_stamp_line

        line = specialist_stamp_line("black-box", "required", REV, DIGEST)
        self.assertEqual(line, f"- Specialist reviewer: `black-box` (role=`required`, policy=`{REV}`, brief=`{DIGEST}`)\n")
        want = {"reviewer_id": "black-box", "role": "required", "policy_revision": REV, "brief_sha256": DIGEST}
        body = f"## Factonio Specialist Review Card\n- Repository: `a/b`\n{line}\n## Specialist Brief\nx\n"
        self.assertEqual(parse_specialist_stamp(body), want)
        none_line = specialist_stamp_line("maint", "advisory", None, DIGEST)
        self.assertEqual((parse_specialist_stamp(none_line) or {}).get("reviewer_id"), "maint")
        self.assertIsNone((parse_specialist_stamp(none_line) or {"policy_revision": 1})["policy_revision"])
        forged = f"## Card\n- Repository: `a/b`\n\n## Specialist Brief\n{line}"
        self.assertIsNone(parse_specialist_stamp(forged), "a stamp inside the brief is never trusted")
        self.assertIsNone(parse_specialist_stamp(f"## Card\n{line}{none_line}"), "two stamps are ambiguous")
        for bad in (line.replace("required", "blocking"), line.replace(DIGEST, DIGEST[:63]),
                    line.replace("`black-box`", "`Black-Box`"), "", None, 7):
            self.assertIsNone(parse_specialist_stamp(bad), bad)
        for args in (("Bad", "required", REV, DIGEST), ("ok", "optional", REV, DIGEST), ("ok", "required", "x", DIGEST),
                     ("ok", "required", REV, "y"), ("ok", "required", "", DIGEST), ("a`b", "required", REV, DIGEST)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                specialist_stamp_line(*args)


def _specialist_task(title: str, verdict: str = "reject") -> tuple[dict[str, Any], list[dict[str, Any]]]:
    from factonio.verification.panel_parts.stamps import specialist_stamp_line

    body = (f"## Factonio Specialist Review Card\n- Repository: `acme/svc`\n"
            f"- Local branch target: `feat/x` (base=`main`, head=`{SHA}`)\n- Unit: `u1`\n"
            f"- Verification panel: `vp_abc123` (rigor=`high`, vendor=`openai`, model=`gpt-5`)\n"
            f"{specialist_stamp_line('black-box', 'required', REV, DIGEST)}")
    task = {"id": "t_spec", "title": title, "status": "done", "workstream": "ws", "assignee": "factonio",
            "skills": '["factonio:verify-specialist"]', "body": body, "created_at": 10.0, "completed_at": 20.0}
    runs = [{"id": 1, "task_id": "t_spec", "status": "done", "outcome": "completed", "started_at": 10.0,
             "ended_at": 20.0, "metadata": json.dumps({"verdict": verdict, "reviewer_id": "black-box",
                                                       "head_sha": SHA, "reason": "r", "findings": []})}]
    return task, runs


class TestBuiltInReadersIgnoreSpecialistCards(unittest.TestCase):
    """Audit of every `classify_phase` / `VERIFY_PHASES` / `CARD_PHASES` consumer: a specialist Card (even one titled
    like a built-in check, with a panel stamp and a rejecting verdict) is never a built-in check, lane or vote."""

    TITLES = ("[verify:code] acme/svc@feat/x", "[verify:behavior] black-box acme/svc@feat/x", "Code Check")

    def test_verification_readers(self):
        from factonio.verification import panel

        for title in self.TITLES:
            task, runs = _specialist_task(title)
            with self.subTest(title=title):
                self.assertEqual(panel.classify_phase(task), "verify-specialist")
                self.assertNotIn(panel.classify_phase(task), panel.VERIFY_PHASES)
                # Not a verify-phase verdict fallback: no inferred pass for a done card without a verdict.
                self.assertIsNone(panel.card_verdict("verify-specialist", "done", []))
                matched = panel._match_local_verify_cards([task], {"t_spec": runs}, branch="feat/x", sha=SHA,
                                                          repo_key="acme/svc")
                self.assertEqual(matched, [], "a specialist Card is never a local Code/Behavior Check lane")

    def test_panel_lanes_never_include_a_specialist_card(self):
        from factonio.verification import panel

        task, runs = _specialist_task(self.TITLES[0])
        with unittest.mock.patch.object(panel, "query_panel_tasks", return_value=([task], {"t_spec": runs})):
            self.assertEqual(panel.load_panel_lanes(PLUGIN_ROOT / "missing.db"), {})

    def test_metrics_and_insights_do_not_count_specialist_verdicts(self):
        from factonio.metrics import kpi
        from factonio.projections import insights

        task, runs = _specialist_task(self.TITLES[0])
        acc = kpi._tally_metric_tasks([task], {"t_spec": runs}, kpi._empty_kanban_metrics("all", None)["totals"])
        self.assertEqual(acc["verdicts"], {k: {"pass": 0, "reject": 0, "inconclusive": 0} for k in ("code", "behavior")})
        self.assertEqual(acc["panel_lanes"], {})
        self.assertTrue(all(v["count"] == 0 for v in acc["phase_counts"].values()))
        kinds = {f.kind for f in insights.card_facts([task], {"t_spec": runs})}
        self.assertFalse(kinds & {"code", "behavior"} or any(k.startswith("phase:") for k in kinds), kinds)

    def _metrics_db(self, path: Any, extra: tuple[tuple[Any, ...], ...] = ()) -> Any:
        import sqlite3

        from factonio.foundation.store_kanban import KANBAN_WORKSTREAM_COLUMN

        path.unlink(missing_ok=True)
        rows = (("t_build", "[build] SDK", "done", "ws", '["factonio:build"]', 1.0, 2.0, ""),
                ("t_code", "[verify:code] acme/svc#1", "done", "ws", '["factonio:verify-code"]', 3.0, 4.0, "")) + extra
        with closing(sqlite3.connect(path)) as con, con:
            con.executescript(f"CREATE TABLE tasks (id TEXT, title TEXT, status TEXT, {KANBAN_WORKSTREAM_COLUMN} TEXT, "
                              "skills TEXT, created_at REAL, completed_at REAL, consecutive_failures INTEGER, "
                              "result TEXT, body TEXT, assignee TEXT); CREATE TABLE task_runs (id INTEGER, "
                              "task_id TEXT, started_at REAL, ended_at REAL, outcome TEXT, metadata TEXT);")
            con.executemany("INSERT INTO tasks VALUES (?,?,?,?,?,?,?,0,'',?,'factonio')", rows)
            con.executemany("INSERT INTO task_runs VALUES (?,?,?,?,'completed',?)", [
                (1, "t_build", 1.0, 2.0, "{}"), (2, "t_code", 3.0, 4.0, json.dumps({"verdict": "pass"})),
                (3, "t_spec", 5.0, 6.0, json.dumps({"verdict": "reject", "reason": "r"}))])
        return path

    def test_existing_aggregate_metrics_ignore_specialist_cards(self):
        import sqlite3

        from factonio.metrics import kpi

        body = _specialist_task(self.TITLES[0])[0]["body"]
        skills = '["factonio:verify-specialist"]'
        cases = {
            "blocked, own workstream": (("t_spec", self.TITLES[0], "blocked", "specialist-only-ws", skills, 5.0,
                                         None, body),),
            "mixed, shared workstream": (("t_spec", self.TITLES[1], "done", "ws", skills, 5.0, 6.0, body),
                                         ("t_spec2", "Code Check", "running", "ws", skills, 7.0, None, body)),
        }
        with isolated_hermes_home() as home:
            db = home / "kanban.db"
            for ws in (None, "ws", "specialist-only-ws"):
                base = kpi._compute_kanban_metrics(self._metrics_db(db), range_key="all", workstream=ws,
                                                   assignee="factonio", now=100.0)
                if ws != "specialist-only-ws":
                    self.assertEqual((base["totals"]["cards"], base["verification"]["code"]["pass"]), (2, 1))
                for name, extra in cases.items():
                    with self.subTest(case=name, workstream=ws):
                        got = kpi._compute_kanban_metrics(self._metrics_db(db, extra), range_key="all",
                                                          workstream=ws, assignee="factonio", now=100.0)
                        self.assertEqual(got, base, "existing metrics must ignore specialist Cards")
                        with closing(sqlite3.connect(db)) as con:
                            con.row_factory = sqlite3.Row
                            ids = [t["id"] for t in kpi.metric_tasks(con, assignee="factonio", workstream=None,
                                                                     cutoff=None)]
                            self.assertEqual(ids, ["t_build", "t_code"], "built-ins kept, specialists dropped")
                            # Visibility outside metrics: the Card is still on the board.
                            seen = {r[0] for r in con.execute("SELECT id FROM tasks")}
                            self.assertTrue({e[0] for e in extra} <= seen)

    def test_runtime_and_workstream_readers(self):
        from factonio.metrics import card_summaries
        from factonio.metrics.workstream_summary import core
        from factonio.runtime import otlp_sinks

        task, runs = _specialist_task(self.TITLES[0])
        facts = otlp_sinks.card_facts(task, runs)
        self.assertEqual((facts.phase, facts.verdict), ("verify-specialist", ""))
        card = {"id": "t_spec", "phase": "verify-specialist", "status": "done", "verdict": "reject",
                "local_target": {"repo": "acme/svc", "branch": "feat/x", "head_sha": SHA}, "pr": None}
        self.assertNotIn(core.norm_phase(card), core.UNIT_PHASES)
        self.assertIsNone(core.publish_target(card), "a specialist Card is never a publishable Build target")
        self.assertFalse(core._is_local_lane(card, "acme/svc", "feat/x", SHA))
        self.assertFalse(card_summaries.is_boilerplate_verify({"phase": "verify-specialist", "title": "SDK"}))
        self.assertEqual(card_summaries.unit_key_candidates(card), set())

    def test_taxonomy_labels_the_phase_without_calling_it_a_check(self):
        from factonio.projections import taxonomy

        labels = dict(taxonomy.CARD_PHASES_LABELS)
        self.assertEqual(labels["verify-specialist"], "Specialist review")
        self.assertNotIn("Check", labels["verify-specialist"])

    def test_information_barrier_hides_holdouts_like_code_check(self):
        from factonio.evals import eval_skills as ev

        self.assertEqual(ev.normalize_phase("verify_specialist"), "verify-specialist")
        leak = ev.audit_barrier_leaks([{"tool": "read_file", "args": {"path": "runs/t/holdout/s1.md"}}],
                                      phase="verify-specialist")
        self.assertFalse(leak["clean"])
        ok = ev.audit_barrier_leaks([{"tool": "terminal", "args": {"command": "git diff origin/main...HEAD"}}],
                                    phase="verify-specialist")
        self.assertTrue(ok["clean"])

    def test_specialist_reason_must_be_a_nonblank_completed_value(self):
        from factonio.evals.eval_skills import score_rubric_compliance

        def scored(reason: Any) -> dict[str, Any]:
            done = {"verdict": "pass", "head_sha": "c" * 40, "reason": reason}
            return score_rubric_compliance(f"ran git diff origin/main...HEAD\nkanban_complete {json.dumps(done)}",
                                           phase="verify-specialist")

        for blank in ("", "   ", "\t\n", None):
            with self.subTest(reason=blank):
                self.assertEqual(scored(blank)["failed"], ["reason"])
        self.assertEqual(scored("  No public method removed.  ")["failed"], [])
        for reason, failed in (("ok", []), (" ", ["reason"])):
            steps = [{"tool": "terminal", "args": {"command": "git diff origin/main...HEAD"}},
                     {"tool": "kanban_complete", "args": {"metadata": json.dumps(
                         {"verdict": "reject", "head_sha": "c" * 40, "reason": reason})}}]
            self.assertEqual(score_rubric_compliance(steps, phase="verify-specialist")["failed"], failed)
        prose = score_rubric_compliance("git diff; verdict pass; the reason is clear; " + "c" * 40,
                                        phase="verify-specialist")
        self.assertIn("reason", prose["failed"], "the word alone is not a completed reason")

class TestSpecialistsListCli(unittest.TestCase):
    def _run(self, *argv: str) -> tuple[int, str, str]:
        import argparse

        from factonio.entrypoints.commands import handle_cli, setup_parser

        parser = argparse.ArgumentParser(prog="hermes factonio")
        setup_parser(parser)
        out, err, code = io.StringIO(), io.StringIO(), 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                handle_cli(parser.parse_args(list(argv)), PLUGIN_ROOT)
            except SystemExit as exc:
                code = int(exc.code or 0)
        return code, out.getvalue(), err.getvalue()

    def _registry(self, home: Any, policy: Any = None, *, absent: bool = False) -> bytes:
        entry: dict[str, Any] = {"repo": "acme/svc", "slug": "acme-svc", "forge": "github",
                                 "models": {"verify_code": {"provider": "openai", "model": "gpt-5-codex"}}}
        if not absent:
            entry["specialist_reviewers"] = policy
        path = home / "plugin-data" / "factonio" / "repos.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"acme-svc": entry}), encoding="utf-8")
        return path.read_bytes()

    def test_lists_a_configured_policy_read_only(self):
        with isolated_hermes_home() as home:
            before = self._registry(home, POLICY)
            code, out, _ = self._run("specialists", "list", "acme/svc", "--json")
            self.assertEqual(code, 0, out)
            res = json.loads(out)
            self.assertEqual((res["ok"], res["repo"]), (True, "acme-svc"))
            view = res["specialist_policy"]
            self.assertEqual(view["required_policy_revision"], _rev(POLICY))
            self.assertEqual(view["reviewers"][0]["resolved_model"]["model"], "gpt-5-codex")
            self.assertEqual(view["reviewers"][0]["model"], {"selection": "inherit"})
            self.assertEqual(view["reviewers"][1]["resolved_model"]["model"], "gpt-5")
            self.assertEqual((home / "plugin-data" / "factonio" / "repos.json").read_bytes(), before)
            self.assertFalse((home / "plugin-data" / "factonio" / "trail.db").exists())
            code, text, _ = self._run("specialists", "list", "acme-svc")
            self.assertEqual(code, 0)
            self.assertIn("sdk-compat (required): SDK compatibility [model inherit: openai/gpt-5-codex", text)

    def test_no_reviewers_prints_an_empty_list(self):
        with isolated_hermes_home() as home:
            self._registry(home, absent=True)
            code, out, _ = self._run("specialists", "list", "acme/svc", "--json")
            self.assertEqual(code, 0)
            view = json.loads(out)["specialist_policy"]
            self.assertEqual((view["reviewers"], view["required_policy_revision"], view["valid"]), ([], None, True))
            code, text, _ = self._run("specialists", "list", "acme/svc")
            self.assertIn("(none configured)", text)

    def test_invalid_stored_policy_exits_1_and_is_never_empty(self):
        for bad in (None, {}, [reviewer(role="optional")], [reviewer(), reviewer()]):
            with self.subTest(bad=bad), isolated_hermes_home() as home:
                before = self._registry(home, bad)
                code, out, _ = self._run("specialists", "list", "acme/svc", "--json")
                self.assertEqual(code, 1, out)
                res = json.loads(out)
                self.assertFalse(res["ok"])
                self.assertFalse(res["specialist_policy"]["valid"])
                self.assertTrue(res["specialist_policy"]["error"])
                self.assertEqual((home / "plugin-data" / "factonio" / "repos.json").read_bytes(), before)
                code, _, err = self._run("specialists", "list", "acme/svc")
                self.assertEqual(code, 1)
                self.assertIn("stored policy is invalid", err)

    def test_unknown_repo_and_unreadable_registry_fail_closed(self):
        with isolated_hermes_home() as home:
            code, out, _ = self._run("specialists", "list", "acme/none", "--json")
            self.assertEqual(code, 1)
            self.assertIn("not registered", json.loads(out)["error"])
            path = home / "plugin-data" / "factonio" / "repos.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{not json", encoding="utf-8")
            code, out, _ = self._run("specialists", "list", "acme/svc", "--json")
            self.assertEqual(code, 1)
            self.assertFalse(json.loads(out)["ok"])

    def test_only_read_only_actions_exist(self):
        code, _, err = self._run("specialists", "set", "acme/svc")
        self.assertEqual(code, 2)
        self.assertIn("invalid choice", err)
        from factonio.entrypoints.commands_specialists import SPECIALISTS_ACTIONS

        self.assertEqual(SPECIALISTS_ACTIONS, ("list", "status"))


if __name__ == "__main__":
    unittest.main()
