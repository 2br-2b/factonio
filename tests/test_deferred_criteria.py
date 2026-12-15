"""Pure core of deferred Merge Gate criteria (`verification.deferred_criteria`): fail-closed parsing, structured
supersession of a deferral-only ``inconclusive`` Behavior Check, and the landing ``ci_status`` fact."""

from __future__ import annotations

import json
import math
import re
import unittest
from typing import Any

from factonio.verification.deferred_criteria import (
    DEFERRED_CRITERIA_FIELD,
    DEFERRED_CRITERIA_KINDS,
    INCONCLUSIVE_CAUSE_DEFERRED,
    INCONCLUSIVE_CAUSE_FIELD,
    LAND_STORES,
    deferral_ci_status,
    deferred_kinds,
    raw_success,
    store_loss_refusal,
    superseded_card_ids,
)
from tests._env import PLUGIN_ROOT

CHECKS = {"criterion": "CI concludes success."}
REVIEW = {"criterion": "No unresolved review threads."}


def _crit(kind: str, **over: Any) -> dict[str, Any]:
    return {"kind": kind, "criterion": CHECKS["criterion"], **over}


def _lane(task_id: str, verdict: str, created_at: Any, *, phase: str = "verify-behavior", status: str = "done",
          panel_id: Any = None, base: str = "main", **meta: Any) -> dict[str, Any]:
    return {"task_id": task_id, "phase": phase, "status": status, "verdict": verdict, "panel_id": panel_id,
            "base": base, "created_at": created_at, "metadata": {"verdict": verdict, **meta}}


DEFER = [_crit("forge_checks")]
EARLIER: dict[str, Any] = {"deferred_criteria": DEFER, "inconclusive_cause": "deferred_criteria"}


class DeferredKinds(unittest.TestCase):
    def test_vocabulary_is_closed(self):
        self.assertEqual(DEFERRED_CRITERIA_KINDS, ("forge_checks", "forge_review"))

    def test_absent_is_empty_and_well_formed_lists_parse(self):
        self.assertEqual(deferred_kinds({}), frozenset())
        self.assertEqual(deferred_kinds({"verdict": "pass"}), frozenset())
        self.assertEqual(deferred_kinds({"deferred_criteria": []}), frozenset())
        both = [_crit("forge_checks"), {"kind": "forge_review", **REVIEW}, _crit("forge_checks")]
        self.assertEqual(deferred_kinds({"deferred_criteria": both}), frozenset(DEFERRED_CRITERIA_KINDS))

    def test_malformed_is_none(self):
        cases = {
            "not a mapping": None,
            "metadata list": [],
            "null value": {"deferred_criteria": None},
            "string value": {"deferred_criteria": "forge_checks"},
            "dict value": {"deferred_criteria": {"kind": "forge_checks", "criterion": "x"}},
            "non-object entry": {"deferred_criteria": ["forge_checks"]},
            "unknown kind": {"deferred_criteria": [_crit("deploy_preview")]},
            "kind case": {"deferred_criteria": [_crit("FORGE_CHECKS")]},
            "missing criterion": {"deferred_criteria": [{"kind": "forge_checks"}]},
            "missing kind": {"deferred_criteria": [{"criterion": "x"}]},
            "empty criterion": {"deferred_criteria": [_crit("forge_checks", criterion="")]},
            "blank criterion": {"deferred_criteria": [_crit("forge_checks", criterion=" \t\n")]},
            "NUL criterion": {"deferred_criteria": [_crit("forge_checks", criterion="ok\x00")]},
            "non-string criterion": {"deferred_criteria": [_crit("forge_checks", criterion=1)]},
            "extra key": {"deferred_criteria": [_crit("forge_checks", note="x")]},
            "one bad among good": {"deferred_criteria": [_crit("forge_checks"), _crit("forge_ci")]},
        }
        for name, meta in cases.items():
            with self.subTest(name):
                self.assertIsNone(deferred_kinds(meta))


class Supersession(unittest.TestCase):
    def test_strictly_newer_pass_deferring_a_superset_supersedes(self):
        lanes = [_lane("old", "inconclusive", 100, **EARLIER), _lane("new", "pass", 101, deferred_criteria=DEFER),
                 _lane("code", "pass", 100, phase="verify-code")]
        self.assertEqual(superseded_card_ids(lanes), frozenset({"old"}))
        wider = [*DEFER, {"kind": "forge_review", **REVIEW}]
        self.assertEqual(superseded_card_ids([lanes[0], _lane("new", "pass", 100.5, deferred_criteria=wider)]),
                         frozenset({"old"}))

    def test_never_superseded(self):
        later = _lane("new", "pass", 101, deferred_criteria=DEFER)
        cases = {
            "reject": _lane("old", "reject", 100, **EARLIER),
            "code check": _lane("old", "inconclusive", 100, phase="verify-code", **EARLIER),
            "panel lane": _lane("old", "inconclusive", 100, panel_id="vp_1", **EARLIER),
            "not done": _lane("old", "inconclusive", 100, status="blocked", **EARLIER),
            "no cause": _lane("old", "inconclusive", 100, deferred_criteria=DEFER),
            "other cause": _lane("old", "inconclusive", 100, deferred_criteria=DEFER, inconclusive_cause="other"),
            "cause without deferral": _lane("old", "inconclusive", 100, inconclusive_cause="deferred_criteria"),
            "empty deferral": _lane("old", "inconclusive", 100, deferred_criteria=[],
                                    inconclusive_cause="deferred_criteria"),
            "malformed deferral": _lane("old", "inconclusive", 100, deferred_criteria=[_crit("x")],
                                        inconclusive_cause="deferred_criteria"),
            "bad created_at": _lane("old", "inconclusive", "100", **EARLIER),
        }
        for name, earlier in cases.items():
            with self.subTest(name):
                self.assertEqual(superseded_card_ids([earlier, later]), frozenset())

    def test_the_later_pass_must_qualify(self):
        earlier = _lane("old", "inconclusive", 100, **EARLIER)
        cases = {
            "same second": _lane("new", "pass", 100, deferred_criteria=DEFER),
            "older": _lane("new", "pass", 99, deferred_criteria=DEFER),
            "drops the deferral": _lane("new", "pass", 101),
            "defers another kind": _lane("new", "pass", 101, deferred_criteria=[{"kind": "forge_review", **REVIEW}]),
            "malformed deferral": _lane("new", "pass", 101, deferred_criteria=[_crit("x")]),
            "another base": _lane("new", "pass", 101, base="release", deferred_criteria=DEFER),
            "inconclusive": _lane("new", "inconclusive", 101, **EARLIER),
            "not done": _lane("new", "pass", 101, status="running", deferred_criteria=DEFER),
            "code check": _lane("new", "pass", 101, phase="verify-code", deferred_criteria=DEFER),
            "panel lane": _lane("new", "pass", 101, panel_id="vp_1", deferred_criteria=DEFER),
            "NaN created_at": _lane("new", "pass", math.nan, deferred_criteria=DEFER),
            "bool created_at": _lane("new", "pass", True, deferred_criteria=DEFER),
        }
        for name, later in cases.items():
            with self.subTest(name):
                self.assertEqual(superseded_card_ids([earlier, later]), frozenset())

    def test_a_later_inconclusive_is_never_superseded_by_an_earlier_pass(self):
        lanes = [_lane("pass", "pass", 100, deferred_criteria=DEFER), _lane("late", "inconclusive", 101, **EARLIER)]
        self.assertEqual(superseded_card_ids(lanes), frozenset())


def _checks(passed: int = 1, failed: int = 0, pending: int = 0) -> dict[str, list[str]]:
    return {"passed": [f"p{i}" for i in range(passed)], "failed": [f"f{i}" for i in range(failed)],
            "pending": [f"w{i}" for i in range(pending)]}


def _raw(*conclusions: Any) -> list[dict[str, Any]]:
    return [{"name": f"c{i}", "raw": c} for i, c in enumerate(conclusions)]


CLEAR = {"review_threads": [], "human_approval": [], "ci_failed": []}


class DeferralCiStatus(unittest.TestCase):
    def _decide(self, kinds: Any, *, ci: Any = "green", forge: Any = "github", checks: Any = None,
                categories: Any = None, details: Any = None) -> tuple[Any, Any]:
        success = "success" if forge == "gitlab" else "SUCCESS"
        return deferral_ci_status(ci, kinds, forge=forge, checks=_checks() if checks is None else checks,
                                  check_conclusions=_raw(success) if details is None else details,
                                  blocker_categories=CLEAR if categories is None else categories)

    def test_no_deferral_keeps_the_gate_unchanged(self):
        for ci in ("green", "pending", "failing", "error", None):
            for forge in ("github", "gitlab", "local"):
                with self.subTest(ci=ci, forge=forge):
                    self.assertEqual(self._decide(frozenset(), ci=ci, forge=forge, checks=_checks(0)), (ci, None))

    def test_forge_checks_needs_a_reported_green_check_at_the_head(self):
        kinds = frozenset({"forge_checks"})
        self.assertEqual(self._decide(kinds), ("green", None))
        cases = {"zero checks": (_checks(0), "pending", "no checks reported"),
                 "pending": (_checks(1, pending=1), "pending", "pending"),
                 "failed": (_checks(1, failed=1), "failing", "failed"),
                 "unreadable": ({"passed": ["a"]}, "failing", "no readable checks"),
                 "not a mapping": ("green", "failing", "no readable checks")}
        for name, (checks, status, phrase) in cases.items():
            with self.subTest(name):
                got, why = self._decide(kinds, checks=checks)
                self.assertEqual(got, status)
                self.assertIn("forge_checks", why)
                self.assertIn(phrase, why)

    def test_forge_checks_needs_a_raw_success_conclusion_and_nothing_else(self):
        kinds = frozenset({"forge_checks"})
        github = ("NEUTRAL", "SKIPPED", "STALE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE",
                  "FAILURE", "ERROR", "PENDING", "EXPECTED", "success", "Success", " SUCCESS", "SUCCESS\x00", "",
                  None, 1, True, ["SUCCESS"], "FUTURE_VALUE")
        gitlab = ("SUCCESS", "Success", "skipped", "manual", "canceled", "failed", "created", "", None, "future")
        for forge, values in (("github", github), ("gitlab", gitlab)):
            for raw in values:
                with self.subTest(forge=forge, raw=raw):
                    got, why = self._decide(kinds, forge=forge, details=_raw(raw))
                    self.assertEqual(got, "failing")
                    self.assertIn("forge_checks", why)
                    self.assertIn("no check concluded SUCCESS", why)
        for name, details in {"no conclusions": [], "malformed rows": ["SUCCESS", {"status": "SUCCESS"}, None],
                              "wrong forge's success": _raw("success")}.items():
            with self.subTest(name):
                self.assertEqual(self._decide(kinds, details=details)[0], "failing")
        for name, details in {"unreadable": None, "not a list": {"raw": "SUCCESS"}}.items():
            with self.subTest(name):
                got, why = deferral_ci_status("green", kinds, forge="github", checks=_checks(),
                                              check_conclusions=details, blocker_categories=CLEAR)
                self.assertEqual((got, "no readable checks" in why), ("failing", True))
        self.assertEqual(self._decide(kinds, checks=_checks(2), details=_raw("NEUTRAL", "SUCCESS")), ("green", None))
        self.assertEqual(self._decide(kinds, forge="gitlab", details=_raw("skipped", "success")), ("green", None))
        self.assertEqual(self._decide(frozenset(), details=_raw("NEUTRAL")), ("green", None))  # no deferral

    def test_raw_success_is_an_exact_per_forge_allowlist(self):
        self.assertEqual([raw_success("github", v) for v in ("SUCCESS", "success", "NEUTRAL")], [True, False, False])
        self.assertEqual([raw_success("gitlab", v) for v in ("success", "SUCCESS", "skipped")], [True, False, False])
        for forge in ("local", "bitbucket", None, 1):
            self.assertFalse(raw_success(forge, "SUCCESS"))
            self.assertFalse(raw_success(forge, "success"))

    def test_forge_review_needs_clear_review_rules(self):
        kinds = frozenset({"forge_review"})
        self.assertEqual(self._decide(kinds, checks=_checks(0)), ("green", None))
        for name, categories in {"threads": {**CLEAR, "review_threads": ["Unresolved review threads (1)"]},
                                 "decision": {**CLEAR, "human_approval": ["Review decision is CHANGES_REQUESTED"]},
                                 "malformed category": {**CLEAR, "review_threads": "x"},
                                 "unreadable": None}.items():
            with self.subTest(name):
                got, why = deferral_ci_status("green", kinds, forge="gitlab", checks=_checks(),
                                              check_conclusions=_raw("success"), blocker_categories=categories)
                self.assertEqual(got, "failing")
                self.assertIn("forge_review", why)

    def test_both_kinds_report_every_unmet_one(self):
        got, why = self._decide(frozenset(DEFERRED_CRITERIA_KINDS), checks=_checks(0),
                                categories={**CLEAR, "review_threads": ["t"]})
        self.assertEqual(got, "failing")
        self.assertIn("forge_checks", why)
        self.assertIn("forge_review", why)

    def test_malformed_or_local_refuses_and_a_refusing_gate_is_kept(self):
        got, why = self._decide(None)
        self.assertEqual(got, "failing")
        self.assertIn("malformed", why)
        for forge in ("local", "bitbucket", None):
            with self.subTest(forge=forge):
                got, why = self._decide(frozenset({"forge_review"}), forge=forge)
                self.assertEqual(got, "failing")
                self.assertIn("forge_review", why)
        self.assertEqual(self._decide(frozenset({"forge_checks"}), ci="failing", checks=_checks(0))[0], "failing")
        self.assertEqual(self._decide(None, ci="pending")[0], "pending")


HEALTHY = {store: None for store in LAND_STORES}


class StoreLossRefusal(unittest.TestCase):
    """The owner's single fail-closed rule: any lost store refuses every Change; a tracked Change also refuses when
    the board no longer holds its Verification cards; an untracked Change with healthy stores is never refused."""

    def test_any_lost_store_refuses_every_change_and_names_the_store(self):
        self.assertEqual(LAND_STORES, ("kanban.db", "trail.db"))
        for store in LAND_STORES:
            for state in ("missing", "unreadable or corrupt"):
                for tracked in (False, True):
                    with self.subTest(store=store, state=state, tracked=tracked):
                        why = store_loss_refusal({**HEALTHY, store: state}, tracked=tracked, bound_on_board=True)
                        self.assertIn(f"{store} is {state}", str(why))
        both = store_loss_refusal({"kanban.db": "missing", "trail.db": "missing"})
        self.assertIn("kanban.db is missing", str(both))
        for health in ({}, {"kanban.db": None}, {"trail.db": None}):  # an unreported store is never healthy
            with self.subTest(health=health):
                self.assertIn("unreadable", str(store_loss_refusal(health)))

    def test_an_untracked_change_with_healthy_stores_is_never_refused(self):
        self.assertIsNone(store_loss_refusal(HEALTHY))
        self.assertIsNone(store_loss_refusal(HEALTHY, named=frozenset({"t_x"})))

    def test_a_tracked_change_needs_its_verification_cards_on_the_board(self):
        self.assertIsNone(store_loss_refusal(HEALTHY, tracked=True, named=frozenset({"a", "b"}),
                                             on_board=frozenset({"a", "b", "c"})))
        self.assertIsNone(store_loss_refusal(HEALTHY, tracked=True, bound_on_board=True))
        lost = store_loss_refusal(HEALTHY, tracked=True, named=frozenset({"a", "b"}), on_board=frozenset({"a"}),
                                  bound_on_board=True)
        self.assertIn("card(s) b are", str(lost))
        empty = store_loss_refusal(HEALTHY, tracked=True)  # e.g. only a mechanical_verify row, board recreated empty
        self.assertIn("none of its Verification cards", str(empty))


PARITY_SKILLS = {
    "define": "references/spec-and-modes-reference.md",
    "verify-behavior": "references/harness-and-verdict-reference.md",
    "orchestrator": "references/workflow-reference.md",
}


class SkillVocabularyParity(unittest.TestCase):
    """The skills that declare, defer and act on Merge Gate criteria name the code vocabulary verbatim, so a renamed
    or added kind or field fails here instead of drifting silently out of the agents' instructions."""

    def test_skills_name_every_kind_and_field(self):
        names = (*DEFERRED_CRITERIA_KINDS, DEFERRED_CRITERIA_FIELD, INCONCLUSIVE_CAUSE_FIELD)
        self.assertEqual(set(names), {"forge_checks", "forge_review", "deferred_criteria", "inconclusive_cause"})
        for skill, ref in PARITY_SKILLS.items():
            for rel in ("SKILL.md", ref):
                text = (PLUGIN_ROOT / "skills" / skill / rel).read_text(encoding="utf-8")
                for name in names:
                    with self.subTest(skill=skill, file=rel, name=name):
                        self.assertIn(f"`{name}", text)

    def test_behavior_reference_examples_parse_as_well_formed_deferrals(self):
        ref = (PLUGIN_ROOT / "skills" / "verify-behavior" / PARITY_SKILLS["verify-behavior"]).read_text(encoding="utf-8")
        section = ref.split("## Merge Gate criteria", 1)[1].split("\n## ", 1)[0]
        examples = [json.loads(m) for m in re.findall(r"```json\n(.*?)```", section, re.S)]
        self.assertEqual([m["verdict"] for m in examples], ["pass", "inconclusive"])
        for meta in examples:
            with self.subTest(verdict=meta["verdict"]):
                self.assertTrue(deferred_kinds(meta))
        self.assertNotIn(INCONCLUSIVE_CAUSE_FIELD, examples[0])
        self.assertEqual(examples[1][INCONCLUSIVE_CAUSE_FIELD], INCONCLUSIVE_CAUSE_DEFERRED)
        earlier, later = ({k: v for k, v in m.items() if k != "verdict"} for m in examples[::-1])
        lanes = [_lane("a", "inconclusive", 1.0, **earlier), _lane("b", "pass", 2.0, **later)]
        self.assertEqual(superseded_card_ids(lanes), frozenset({"a"}))

    def test_every_documented_example_defers_only_the_enforced_aggregate(self):
        """Each documented deferral parses with ``deferred_kinds``, and no ``forge_checks`` example names a specific
        workflow or check: the gates enforce only the aggregate, named checks are the forge's branch protection (the
        named-check example records one only as a deferral-only ``inconclusive``, `NamedCheckRecovery`)."""
        entries: list[dict[str, Any]] = []
        for path in sorted((PLUGIN_ROOT / "skills").glob("*/**/*.md")) + sorted((PLUGIN_ROOT / "docs").glob("*.md")):
            text = path.read_text(encoding="utf-8")
            entries += [{"kind": k, "criterion": c, "at": path.name}
                        for k, c in re.findall(r"^\s*- \[ \] `(\w+)`: (.+)$", text, re.M)]
            for block in re.findall(r"```json\n(.*?)```", text, re.S):
                if DEFERRED_CRITERIA_FIELD in block and json.loads(block) != named_check_example():
                    entries += [{**e, "at": path.name} for e in json.loads(block)[DEFERRED_CRITERIA_FIELD]]
        self.assertGreaterEqual(len(entries), 4)
        for entry in entries:
            with self.subTest(entry=entry):
                meta = {DEFERRED_CRITERIA_FIELD: [{"kind": entry["kind"], "criterion": entry["criterion"]}]}
                self.assertEqual(deferred_kinds(meta), frozenset({entry["kind"]}))
                if entry["kind"] == "forge_checks":
                    self.assertNotRegex(entry["criterion"], r"(?i)\.ya?ml|workflow|named")
                    self.assertRegex(entry["criterion"], r"SUCCESS.*none failed or pending")


    def test_named_check_rule_reuses_the_deferral_path(self):
        """A named-check criterion is a deferral-only ``inconclusive`` (never ``pass``), and the Orchestrator and
        Define references say how the contract is amended so a later aggregate deferral supersedes it."""
        limit = ("named forge check: <criterion> - aggregate forge_checks only; named-check enforcement belongs to "
                 "branch protection")
        for skill in ("verify-behavior", "orchestrator"):
            with self.subTest(skill=skill):
                self.assertIn(limit, (PLUGIN_ROOT / "skills" / skill / PARITY_SKILLS[skill]).read_text(encoding="utf-8"))
        ref = _reference("verify-behavior")
        rule = next(line for line in ref.splitlines() if line.startswith("- **Named-check criterion**"))
        for phrase in ("never return `pass`", f'`{INCONCLUSIVE_CAUSE_FIELD}: "{INCONCLUSIVE_CAUSE_DEFERRED}"`',
                       '{"kind": "forge_checks", "criterion": <the criterion text>}', "A `reject` outranks it"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, rule)
        self.assertNotIn("never set `inconclusive_cause`", rule)
        self.assertIn("Behavior Check returns a deferral-only `inconclusive` for it", _reference("define"))


def _reference(skill: str) -> str:
    return (PLUGIN_ROOT / "skills" / skill / PARITY_SKILLS[skill]).read_text(encoding="utf-8")


def _section_json(heading: str) -> list[dict[str, Any]]:
    section = _reference("verify-behavior").split(f"\n## {heading}", 1)[1].split("\n## ", 1)[0]
    return [json.loads(m) for m in re.findall(r"```json\n(.*?)```", section, re.S)]


def named_check_example() -> dict[str, Any]:
    (meta,) = _section_json("Named-check criteria")
    return meta


def aggregate_pass_example() -> dict[str, Any]:
    return next(m for m in _section_json("Merge Gate criteria") if m["verdict"] == "pass")


def _meta(meta: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in meta.items() if k != "verdict"}


class NamedCheckRecovery(unittest.TestCase):
    """The documented named-check recovery (amend the contract, re-verify the same SHA) runs through the real
    supersession: the earlier named-check ``inconclusive`` stops blocking only via the deferral path."""

    def test_named_check_example_is_a_well_formed_forge_checks_deferral(self):
        meta = named_check_example()
        self.assertEqual(meta["verdict"], "inconclusive")
        self.assertEqual(meta[INCONCLUSIVE_CAUSE_FIELD], INCONCLUSIVE_CAUSE_DEFERRED)
        self.assertEqual(deferred_kinds(meta), frozenset({"forge_checks"}))
        (entry,) = meta[DEFERRED_CRITERIA_FIELD]
        self.assertRegex(entry["criterion"], r"\.ya?ml")
        self.assertIn(f"named forge check: {entry['criterion']} - aggregate forge_checks only; named-check "
                      "enforcement belongs to branch protection", meta["disclosed_limits"])

    def _lanes(self, earlier: dict[str, Any], later: dict[str, Any]) -> list[dict[str, Any]]:
        return [_lane("old", "inconclusive", 100, **_meta(earlier)), _lane("new", "pass", 101, **_meta(later)),
                _lane("code", "pass", 100, phase="verify-code")]

    def test_a_later_aggregate_deferring_pass_supersedes_the_named_check_card(self):
        self.assertEqual(superseded_card_ids(self._lanes(named_check_example(), aggregate_pass_example())),
                         frozenset({"old"}))

    def test_negative_controls_keep_the_earlier_card_blocking(self):
        no_cause = {k: v for k, v in named_check_example().items() if k != INCONCLUSIVE_CAUSE_FIELD}
        no_defer = {k: v for k, v in aggregate_pass_example().items() if k != DEFERRED_CRITERIA_FIELD}
        for name, (earlier, later) in {"no inconclusive_cause": (no_cause, aggregate_pass_example()),
                                       "later pass defers nothing": (named_check_example(), no_defer)}.items():
            with self.subTest(name):
                self.assertEqual(superseded_card_ids(self._lanes(earlier, later)), frozenset())

    def test_local_branch_status_is_verified_only_after_the_superseding_pass(self):
        """End to end through `local_branch_verification_status` on a real (isolated) `kanban.db`."""
        from factonio.verification.panel import local_branch_verification_status
        from tests._env import isolated_hermes_home
        from tests._repo_fixtures import _complete

        sha, branch = "a" * 40, "feat/named"
        cases = {"recovered": (named_check_example(), aggregate_pass_example(), True),
                 "no inconclusive_cause": ({k: v for k, v in named_check_example().items()
                                            if k != INCONCLUSIVE_CAUSE_FIELD}, aggregate_pass_example(), False),
                 "later pass defers nothing": (named_check_example(), {k: v for k, v in aggregate_pass_example().items()
                                                                     if k != DEFERRED_CRITERIA_FIELD}, False)}
        for name, (earlier, later, verified) in cases.items():
            with self.subTest(name), isolated_hermes_home() as home:
                from hermes_cli import kanban_db as kb
                from hermes_cli.kanban_db_connect import connect_closing

                body = f"- Repository: `acme/sample`\n- Local branch target: `{branch}` (base=`main`, head=`{sha}`)\n"
                cards = [("code", "pass", {}, 100), ("behavior", "inconclusive", earlier, 100),
                         ("behavior", "pass", later, 101)]
                ids = []
                for kind, verdict, meta, created_at in cards:
                    with connect_closing() as conn:
                        task_id = kb.create_task(conn, title=f"[verify:{kind}] acme/sample@{branch}", body=body,
                                                 assignee="factonio", tenant="t-pub",
                                                 skills=[f"factonio:verify-{kind}"])
                        conn.execute("UPDATE tasks SET created_at = ? WHERE id = ?", (created_at, task_id))
                        conn.commit()
                    _complete(task_id, verdict, phase=f"verify-{kind}", head_sha=sha,
                              **{k: v for k, v in _meta(meta).items() if k not in ("phase", "head_sha")})
                    ids.append(task_id)
                status = local_branch_verification_status(home / "kanban.db", repo="acme/sample", branch=branch,
                                                          head_sha=sha)
                self.assertIs(status["verified"], verified, status["reason"])
                if not verified:
                    self.assertIn(ids[1], status["reason"])


if __name__ == "__main__":
    unittest.main()
