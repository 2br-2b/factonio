"""Zero-I/O mutation-hardening tests for the pure-core `verification.land_gate`: the fail-closed land / publish
authorization tables (`land_authorization`, `publish_authorization`), the facts the shells gather for them
(`approval_status`, `*_gate_facts`, `verify_facts`), the refusals the shells render from a decision
(`stacked_refusal`, `merge_refusal`, `gate_refusal`, `base_refusal`, `decision_refusal`) and `VerifyOutcome`.

Listed for `src/factonio/verification/land_gate.py` in `.factonio/mutation_manifest.json`: the `mutation-core` hook
reruns this module once per injected mutant, so it stays pure in-memory (stdlib `unittest` + `factonio` pure modules
only). End-to-end land / publish behavior lives in the `repos` suites; the Quint model in `test_formal_verification`.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from factonio.verification import land_gate as lg  # noqa: E402

SHA = "a" * 40
OTHER = "b" * 40
GREEN: dict[str, Any] = {
    "ci_status": "green", "conflict": False, "head_status": "exact", "verify_state": "pass", "rigor": "standard",
    "panel_consensus": "none", "specialist_state": "not_applicable", "merge_policy": "auto", "approval": "none",
}
PUBLISHABLE: dict[str, Any] = {"head_status": "exact", "local_verified": True, "specialist_state": "not_applicable",
                               "publish_policy": "auto", "approval": "none"}


def land(**overrides: Any) -> lg.GateDecision:
    return lg.land_authorization(**{**GREEN, **overrides})


def publish(**overrides: Any) -> lg.GateDecision:
    return lg.publish_authorization(**{**PUBLISHABLE, **overrides})


class TestLandAuthorization(unittest.TestCase):
    def test_all_green_auto_lands(self):
        self.assertEqual(land(), lg.GateDecision(True, "ok", "every land-gate rule passes"))
        self.assertEqual(land(verify_state="countersigned"), lg.GateDecision(True, "ok", "every land-gate rule passes"))

    def test_merge_gate_must_be_green(self):
        for ci in ("pending", "failing", "error"):
            self.assertEqual(land(ci_status=ci), lg.GateDecision(False, "merge_gate",
                                                                  f"the Merge Gate is {ci}, not green"))
        for bad in ("GREEN", "", None, 1, ["green"]):
            self.assertEqual(land(ci_status=bad), lg.GateDecision(False, "merge_gate",
                                                                   "the Merge Gate is unknown, not green"), bad)

    def test_conflict_must_be_exactly_false(self):
        refusal = lg.GateDecision(False, "conflict", "the Change conflicts with (or must be rebased onto) its base")
        for bad in (True, None, 0, "", "false"):
            self.assertEqual(land(conflict=bad), refusal, bad)

    def test_head_must_be_exact(self):
        refusal = lg.GateDecision(False, "head_mismatch", "the live head differs from the verified head")
        for bad in ("stale", "EXACT", None):
            self.assertEqual(land(head_status=bad), refusal, bad)

    def test_non_pass_verdicts_refuse(self):
        for state in ("missing", "pending", "reject", "inconclusive", "stale_head"):
            self.assertEqual(land(verify_state=state),
                             lg.GateDecision(False, "verify_state", f"the Verify verdict is {state}"))
        self.assertEqual(land(verify_state="PASS"), lg.GateDecision(False, "verify_state",
                                                                     "the Verify verdict is unknown"))

    def test_any_non_standard_rigor_needs_panel_pass(self):
        for rigor in ("high", "bogus", None):
            for consensus in ("reject", "inconclusive", "pending", "none"):
                self.assertEqual(land(rigor=rigor, panel_consensus=consensus), lg.GateDecision(
                    False, "panel_consensus",
                    f"a high-rigor Change needs pass Verification Panel consensus; it is {consensus}"))
            self.assertTrue(land(rigor=rigor, panel_consensus="pass").allowed)
            # An exact-head owner countersign covers a failing Panel consensus, as it covers a failing verdict.
            self.assertTrue(land(rigor=rigor, panel_consensus="reject", verify_state="countersigned").allowed)
        self.assertEqual(land(rigor="high", panel_consensus="PASS").reason,
                         "a high-rigor Change needs pass Verification Panel consensus; it is unknown")
        self.assertTrue(land(rigor="standard", panel_consensus="reject").allowed)

    def test_untracked_lands_only_at_standard_rigor(self):
        self.assertEqual(land(verify_state="untracked"), lg.GateDecision(True, "ok", "every land-gate rule passes"))
        refusal = lg.GateDecision(False, "panel_consensus", "a high-rigor Change needs pass Verification Panel "
                                                            "consensus; it has no tracked Verification round")
        for rigor in ("high", "bogus", None):
            for consensus in lg.PANEL_CONSENSUS:
                self.assertEqual(land(verify_state="untracked", rigor=rigor, panel_consensus=consensus), refusal)
        self.assertEqual(land(verify_state="untracked", merge_policy="ask").check, "merge_policy")
        self.assertEqual(land(verify_state="untracked", merge_policy="ask", approval="exact_head").check, "ok")
        self.assertEqual(land(verify_state="untracked", ci_status="pending").check, "merge_gate")
        self.assertIn("untracked", lg.VERIFY_STATES)
        self.assertEqual(lg.LANDABLE_VERIFY_STATES, frozenset({"pass", "countersigned", "untracked"}))

    def test_merge_policy_ask_or_unknown_needs_an_exact_head_approval(self):
        for policy, label in (("ask", "ask"), ("bogus", "unknown"), (None, "unknown")):
            self.assertEqual(land(merge_policy=policy), lg.GateDecision(
                False, "merge_policy",
                f"{label} policy requires an explicit human approval to land at the exact head"))
            self.assertEqual(land(merge_policy=policy, approval="stale_head"), lg.GateDecision(
                False, "merge_policy", "the human approval to land names another head; approve the exact head again"))
            self.assertEqual(land(merge_policy=policy, approval="EXACT_HEAD").check, "merge_policy")
            self.assertEqual(land(merge_policy=policy, approval="exact_head").check, "ok")
        self.assertTrue(land(merge_policy="auto", approval="stale_head").allowed)

    def test_rules_refuse_in_order(self):
        worst = {"ci_status": "failing", "conflict": True, "head_status": "stale", "verify_state": "reject",
                 "rigor": "high", "panel_consensus": "reject", "specialist_state": "blocked", "merge_policy": "ask",
                 "approval": "none"}
        seen = []
        for key in ("head_status", "ci_status", "conflict", "verify_state", "panel_consensus", "specialist_state",
                    "approval"):
            decision = lg.land_authorization(**worst)
            seen.append(decision.check)
            worst[key] = {"ci_status": "green", "conflict": False, "head_status": "exact", "verify_state": "pass",
                          "panel_consensus": "pass", "specialist_state": "pass", "approval": "exact_head"}[key]
        seen.append(lg.land_authorization(**worst).check)
        self.assertEqual(tuple(seen), lg.LAND_CHECKS)


class TestPublishAuthorization(unittest.TestCase):
    def test_verified_exact_head_auto_publishes(self):
        self.assertEqual(publish(), lg.GateDecision(True, "ok", "every publish-gate rule passes"))

    def test_head_drift_then_local_verification(self):
        self.assertEqual(publish(head_status="stale", local_verified=False), lg.GateDecision(
            False, "head_drift", "the local branch moved off the verified head"))
        for bad in (False, None, 1, "true"):
            self.assertEqual(publish(local_verified=bad), lg.GateDecision(
                False, "local_verification", "the exact head is not locally verified"), bad)

    def test_publish_policy_ask_or_unknown_needs_an_exact_head_approval(self):
        for policy, label in (("ask", "ask"), ("never", "unknown")):
            self.assertEqual(publish(publish_policy=policy), lg.GateDecision(
                False, "publish_policy",
                f"{label} policy requires an explicit human approval to publish at the exact head"))
            self.assertEqual(publish(publish_policy=policy, approval="stale_head").reason,
                             "the human approval to publish names another head; approve the exact head again")
            self.assertTrue(publish(publish_policy=policy, approval="exact_head").allowed)
        self.assertEqual(lg.PUBLISH_CHECKS, ("head_drift", "local_verification", "specialist_review", "publish_policy",
                                             "ok"))


def refused(check: str) -> lg.GateDecision:
    return lg.GateDecision(False, check, f"{check} reason")


ALLOWED = lg.GateDecision(True, "ok", "every land-gate rule passes")


class TestShellFacts(unittest.TestCase):
    def test_needs_approval_exempts_only_auto(self):
        self.assertFalse(lg.needs_approval("auto"))
        for policy in ("ask", "AUTO", "", None, "never"):
            self.assertTrue(lg.needs_approval(policy), policy)

    def test_approval_status(self):
        self.assertEqual(lg.approval_status(None, SHA), "none")
        self.assertEqual(lg.approval_status(SHA, SHA), "exact_head")
        self.assertEqual(lg.approval_status(OTHER, SHA), "stale_head")
        self.assertEqual(lg.approval_status("", SHA), "stale_head")
        self.assertEqual(lg.approval_status(SHA, None), "stale_head")
        for approved, head in ((SHA.upper(), SHA), (SHA, SHA.upper()), ("C" * 64, "c" * 64)):
            self.assertEqual(lg.approval_status(approved, head), "exact_head", approved)
        for approved, head in (("main", "main"), ("a" * 39, "a" * 39), ("a" * 41, "a" * 41), ("g" * 40, "g" * 40),
                               (SHA, "main"), ("c" * 64, "c" * 40), ([SHA], SHA)):
            self.assertEqual(lg.approval_status(approved, head), "stale_head", approved)

    def test_merge_gate_facts(self):
        def facts(**gate: Any) -> tuple[str, bool]:
            got = lg.merge_gate_facts(gate)
            return got["ci_status"], got["conflict"]

        self.assertEqual(facts(ready_to_merge=True), ("green", False))
        self.assertEqual(facts(ready_to_merge=1), ("failing", False))
        self.assertEqual(facts(ready_to_merge=False, blockers=["x"]), ("failing", False))
        self.assertEqual(facts(ready_to_merge=True, blocker_categories={"conflicts": [], "ci_pending": []}),
                         ("green", False))
        self.assertEqual(facts(ready_to_merge=False, blocker_categories={"conflicts": ["c"], "ci_pending": []}),
                         ("green", True))
        self.assertEqual(facts(ready_to_merge=False, blocker_categories={"ci_pending": ["p"]}), ("pending", False))
        self.assertEqual(facts(blocker_categories={"conflicts": ["c"], "ci_pending": ["p"]}), ("pending", True))
        self.assertEqual(facts(blocker_categories={"ci_pending": ["p"], "ci_failed": ["f"]}), ("failing", False))
        self.assertEqual(facts(ready_to_merge=True, blocker_categories={"review_threads": ["t"]}), ("failing", False))
        self.assertEqual(facts(ready_to_merge=True, blocker_categories=[["conflicts"]]), ("green", False))

    def test_pr_gate_facts_head_status(self):
        def head(gate: dict[str, Any], expected: Any = SHA, continuity: bool = False) -> str:
            return lg.pr_gate_facts(gate, expected_head_sha=expected, allow_patch_continuity=continuity)["head_status"]

        live = {"head_sha": OTHER, "ready_to_merge": True}
        self.assertEqual(head({"head_sha": SHA}), "exact")
        self.assertEqual(head(live, expected=None), "exact")
        self.assertEqual(head(live, expected=""), "exact")
        self.assertEqual(head(live), "stale")
        proven = {**live, "patch_continuity": {"continuous": True}}
        self.assertEqual(head(proven), "stale")
        self.assertEqual(head(proven, continuity=True), "exact")
        self.assertEqual(head({**live, "patch_continuity": {"continuous": False}}, continuity=True), "stale")
        self.assertEqual(head({**live, "patch_continuity": "continuous"}, continuity=True), "stale")
        self.assertEqual(lg.pr_gate_facts(live, expected_head_sha=None, allow_patch_continuity=False),
                         {"head_status": "exact", "ci_status": "green", "conflict": False})

    def test_forge_gate_facts(self):
        gate = {"head_sha": SHA, "ready_to_merge": False, "blocker_categories": {"conflicts": ["c"]}}
        self.assertEqual(lg.forge_gate_facts(gate, SHA, landed=False),
                         {"head_status": "exact", "ci_status": "green", "conflict": True})
        self.assertEqual(lg.forge_gate_facts({**gate, "ready_to_merge": False, "blocker_categories": {"ci_failed": [1]}},
                                             SHA, landed=True),
                         {"head_status": "exact", "ci_status": "green", "conflict": False})
        self.assertEqual(lg.forge_gate_facts(gate, OTHER, landed=True)["head_status"], "stale")

    def test_verify_facts(self):
        def facts(outcome: lg.VerifyOutcome, countersigned: bool = False) -> dict[str, str]:
            return lg.verify_facts(outcome, countersigned=countersigned)

        standard = {"rigor": "standard", "panel_consensus": "none"}
        self.assertEqual(facts(lg.VerifyOutcome(None)), {"verify_state": "pass", **standard})
        self.assertEqual(facts(lg.VerifyOutcome(None), True), {"verify_state": "pass", **standard})
        for countersigned in (False, True):
            self.assertEqual(facts(lg.VerifyOutcome(None, untracked=True), countersigned),
                             {"verify_state": "untracked", **standard})
        self.assertEqual(facts(lg.VerifyOutcome("no"), True), {"verify_state": "missing", **standard})
        rejected = lg.VerifyOutcome("no", verdicts={"t1": "inconclusive", "t2": "reject"})
        self.assertEqual(facts(rejected), {"verify_state": "reject", **standard})
        self.assertEqual(facts(lg.VerifyOutcome("no", verdicts={"t1": "inconclusive"})),
                         {"verify_state": "inconclusive", **standard})
        self.assertEqual(facts(rejected, True), {"verify_state": "countersigned", **standard})
        panel = lg.VerifyOutcome("no", panel_id="p1", panel_consensus="inconclusive", panel_round="inconclusive")
        self.assertEqual(facts(panel), {"verify_state": "inconclusive", "rigor": "high",
                                        "panel_consensus": "inconclusive"})
        self.assertEqual(facts(panel, True)["verify_state"], "countersigned")
        self.assertEqual(facts(lg.VerifyOutcome(None, panel_round="pass")),
                         {"verify_state": "pass", "rigor": "high", "panel_consensus": "pass"})
        self.assertEqual(facts(lg.VerifyOutcome("no", panel_round="none"))["rigor"], "high")
        for consensus, state in (("reject", "reject"), ("pass", "missing"), ("pending", "missing"), (None, "missing")):
            refused = lg.VerifyOutcome("no", panel_id="p1", panel_consensus=consensus, panel_round="pass")
            self.assertEqual(facts(refused)["verify_state"], state, consensus)
            self.assertEqual(facts(refused, True)["verify_state"], "countersigned")

    def test_unhashable_verify_state_refuses_instead_of_raising(self):
        for bad in ([], {}, ["pass"]):
            decision = lg.land_authorization(**{**GREEN, "verify_state": bad})
            self.assertEqual((decision.allowed, decision.check, decision.reason),
                             (False, "verify_state", "the Verify verdict is unknown"))

    def test_unread_verify_facts_refuse_and_gate_checks_precede_them(self):
        self.assertEqual(lg.land_authorization(**{**GREEN, **lg.UNREAD_VERIFY}).check, "verify_state")
        self.assertEqual(lg.UNREAD_VERIFY["specialist_state"], "blocked")
        self.assertEqual(lg.GATE_CHECKS, frozenset({"head_mismatch", "merge_gate", "conflict"}))
        self.assertEqual(lg.VERIFY_CHECKS, frozenset({"verify_state", "panel_consensus"}))


class TestMergeRefusal(unittest.TestCase):
    REFUSED = {"ok": False, "merged": False, "queued": False, "refused": True}

    def refusal(self, decision: lg.GateDecision, gate: dict[str, Any], *, continuity: bool = False,
                verify: Any = None) -> Any:
        return lg.merge_refusal(decision, gate, 7, expected_head_sha=SHA, allow_patch_continuity=continuity,
                                verify_refusal=verify)

    def test_allowed_decision_passes(self):
        self.assertIsNone(self.refusal(ALLOWED, {"head_sha": OTHER, "ready_to_merge": False}))

    def test_stacked_pr_refuses_first(self):
        gate = {"is_stacked": True, "base_branch": "feat/a", "default_branch": "main"}
        self.assertEqual(lg.stacked_refusal(gate, 7, False), {**self.REFUSED, "error": (
            "PR #7 is stacked on 'feat/a' (default branch 'main'); merge the stack bottom-up and restack, or pass "
            "allow_stacked_merge=True to merge into the parent branch deliberately"), "gate": gate})
        self.assertIsNone(lg.stacked_refusal(gate, 7, True))
        self.assertIsNone(lg.stacked_refusal({**gate, "is_stacked": False}, 7, False))

    def test_head_mismatch_reports_unproven_patch_continuity(self):
        gate = {"head_sha": OTHER, "ready_to_merge": True}
        error = f"HEAD mismatch: expected {SHA}, live PR is at {OTHER}"
        head = refused("head_mismatch")
        self.assertEqual(self.refusal(head, gate), {**self.REFUSED, "error": error, "gate": gate,
                                                    "patch_continuity": None})
        unproven = {**gate, "patch_continuity": {"continuous": False, "reason": "patch-id mismatch"}}
        self.assertEqual(self.refusal(head, unproven)["error"], error)
        self.assertEqual(self.refusal(head, unproven, continuity=True)["error"],
                         f"{error} (patch continuity not proven: patch-id mismatch)")
        errored = {**gate, "patch_continuity": {"continuous": False, "error": "git failed"}}
        self.assertEqual(self.refusal(head, errored, continuity=True)["patch_continuity"], errored["patch_continuity"])
        self.assertTrue(self.refusal(head, errored, continuity=True)["error"].endswith(
            "(patch continuity not proven: git failed)"))
        self.assertEqual(self.refusal(head, {**gate, "patch_continuity": "yes"}, continuity=True)["error"], error)

    def test_failing_gate_lists_its_blockers(self):
        gate = {"head_sha": SHA, "ready_to_merge": False, "blockers": ["checks pending", "conflicts"]}
        for check in ("merge_gate", "conflict"):
            self.assertEqual(self.refusal(refused(check), gate), {
                **self.REFUSED, "error": "PR failed merge gate: checks pending; conflicts", "gate": gate})
        self.assertEqual(self.refusal(refused("merge_gate"), {"head_sha": SHA})["error"], "PR failed merge gate: ")

    def test_verify_and_policy_refusals_carry_their_check(self):
        gate = {"head_sha": SHA}
        for check in ("verify_state", "panel_consensus"):
            self.assertEqual(self.refusal(refused(check), gate, verify="card t1 rejected"), {
                **self.REFUSED, "check": "verify_state", "gate": gate,
                "error": "PR #7 failed the Verify gate: card t1 rejected"})
            self.assertEqual(self.refusal(refused(check), gate)["error"],
                             f"PR #7 failed the Verify gate: {check} reason")
        self.assertEqual(self.refusal(refused("merge_policy"), gate, verify="ignored"), {
            **self.REFUSED, "check": "merge_policy", "gate": gate, "error": "PR #7: merge_policy reason"})


class TestForgeGateRefusals(unittest.TestCase):
    def test_base_refusal(self):
        self.assertIsNone(lg.base_refusal({"base_branch": "dev"}, None))
        self.assertIsNone(lg.base_refusal({"base_branch": "main"}, "main"))
        self.assertEqual(lg.base_refusal({"base_branch": "dev"}, "main"),
                         "Destination mismatch: landing was approved onto 'main', but the change now lands onto "
                         "'dev'; request a new approval")

    def test_gate_refusal_in_order(self):
        ready = {"ok": True, "head_sha": SHA, "ready_to_merge": True, "is_stacked": False, "change_id": "feat/x"}
        pending = refused("verify_state")
        self.assertIsNone(lg.gate_refusal(pending, ready, SHA, False))
        self.assertIsNone(lg.gate_refusal(ALLOWED, ready, SHA, False))
        self.assertEqual(lg.gate_refusal(refused("head_mismatch"), {**ready, "ok": False, "error": "boom"}, SHA, False),
                         "boom")
        self.assertEqual(lg.gate_refusal(pending, {**ready, "ok": False}, SHA, False), "Merge Gate inspection failed")
        stacked = {**ready, "is_stacked": True, "base_branch": "feat/a", "default_branch": "main"}
        self.assertEqual(lg.gate_refusal(refused("head_mismatch"), stacked, OTHER, False),
                         f"HEAD mismatch: expected {OTHER}, live change is at {SHA}")
        self.assertEqual(lg.gate_refusal(refused("merge_gate"), stacked, SHA, False),
                         "Change feat/x is stacked on 'feat/a' (default branch 'main'); land the stack bottom-up, or "
                         "pass allow_stacked_merge=True")
        self.assertIsNone(lg.gate_refusal(pending, stacked, SHA, True))
        self.assertIsNone(lg.gate_refusal(pending, stacked, SHA, False, landed=True))
        blocked = {**ready, "ready_to_merge": False, "blockers": ["a", "b"]}
        for check in ("merge_gate", "conflict"):
            self.assertEqual(lg.gate_refusal(refused(check), blocked, SHA, False), "Change failed the Merge Gate: a; b")
        self.assertEqual(lg.gate_refusal(refused("merge_gate"), {**ready, "ready_to_merge": False}, SHA, False),
                         "Change failed the Merge Gate: ")

    def test_decision_refusal(self):
        self.assertIsNone(lg.decision_refusal(ALLOWED, "ignored"))
        for check in ("verify_state", "panel_consensus"):
            self.assertEqual(lg.decision_refusal(refused(check), "held"), "held")
            self.assertEqual(lg.decision_refusal(refused(check), None), f"{check} reason")
        self.assertEqual(lg.decision_refusal(refused("merge_policy"), "held"), "merge_policy reason")
        self.assertEqual(lg.decision_refusal(refused("specialist_review"), "held", "sp"), "sp")
        self.assertEqual(lg.decision_refusal(refused("specialist_review"), "held"), "specialist_review reason")
        self.assertEqual(lg.decision_refusal(refused("verify_state"), "held", "sp"), "held")


class TestVerifyOutcome(unittest.TestCase):
    def test_countersignable_needs_a_refusal_and_a_failing_set(self):
        self.assertFalse(lg.VerifyOutcome(None).countersignable)
        self.assertFalse(lg.VerifyOutcome(None).untracked)
        self.assertFalse(lg.VerifyOutcome(None, untracked=True).countersignable)
        self.assertFalse(lg.VerifyOutcome(None, verdicts={"t1": "reject"}).countersignable)
        self.assertFalse(lg.VerifyOutcome("no").countersignable)
        self.assertTrue(lg.VerifyOutcome("no", verdicts={"t1": "reject"}).countersignable)
        self.assertTrue(lg.VerifyOutcome("no", panel_id="p1").countersignable)
        self.assertEqual(lg.VerifyOutcome("no", verdicts={"t2": "reject", "t1": "inconclusive"}).failing_card_ids,
                         ["t1", "t2"])

    def test_records_are_frozen(self):
        for record, attr in ((lg.VerifyOutcome("no"), "refusal"), (lg.GateDecision(True, "ok", ""), "allowed"),
                             (lg.SpecialistDecision("pass", ""), "state")):
            with self.assertRaises(AttributeError):
                setattr(record, attr, None)

    def test_held_refusal(self):
        self.assertEqual(lg.held_refusal(lg.VerifyOutcome("refused")), "refused")
        self.assertEqual(lg.held_refusal(lg.VerifyOutcome("refused", hold="held")), "refused; held")
        self.assertIsNone(lg.held_refusal(lg.VerifyOutcome(None)))


REV = "e" * 64
BRIEF = "d" * 64


class TestSpecialistTables(unittest.TestCase):
    """`specialist_state` in both tables: only `not_applicable` / `pass` / `countersigned` clear a gate."""

    def test_specialist_review_sits_after_panel_and_local_verification(self):
        self.assertEqual(lg.LAND_CHECKS[4:7], ("panel_consensus", "specialist_review", "merge_policy"))
        self.assertEqual(lg.SPECIALIST_CLEAR_STATES, frozenset({"not_applicable", "pass", "countersigned"}))
        for state in lg.SPECIALIST_CLEAR_STATES:
            self.assertTrue(land(specialist_state=state).allowed, state)
            self.assertTrue(publish(specialist_state=state).allowed, state)
        for bad, label in (("blocked", "blocked"), ("PASS", "unknown"), (None, "unknown"), ([], "unknown"),
                           ("stale", "unknown")):
            want = lg.GateDecision(False, "specialist_review", f"the required specialist review is {label}")
            self.assertEqual(land(specialist_state=bad), want, bad)
            self.assertEqual(publish(specialist_state=bad), want, bad)
        # Earlier rules decide first; the consent rule only after the specialist review.
        self.assertEqual(land(specialist_state="blocked", verify_state="reject").check, "verify_state")
        self.assertEqual(land(specialist_state="blocked", rigor="high", panel_consensus="none").check,
                         "panel_consensus")
        self.assertEqual(land(specialist_state="blocked", merge_policy="ask").check, "specialist_review")
        self.assertEqual(publish(specialist_state="blocked", local_verified=False).check, "local_verification")
        self.assertEqual(publish(specialist_state="blocked", publish_policy="ask").check, "specialist_review")


def card(verdict: Any = "pass", **over: Any) -> dict[str, Any]:
    meta = {"verdict": verdict, "reviewer_id": "sdk", "head_sha": SHA, "reason": "ok", "findings": []}
    base = {"status": "done", "phase": "verify-specialist", "outcome": "completed", "metadata": meta,
            "stamp": {"reviewer_id": "sdk", "role": "required", "policy_revision": REV, "brief_sha256": BRIEF},
            "identity": IDENTITY}
    return {**base, **over}


ENTRY = {"id": "sdk", "role": "required", "brief_sha256": BRIEF, "card_id": "t_1"}
IDENTITY = {"repo": "acme/sample", "workstream": "ws", "target": ("change", 21, None, SHA), "round_id": "d_1"}


def rstate(entry: Any = None, c: Any = "default", **kw: Any) -> str:
    return lg.specialist_reviewer_state(ENTRY if entry is None else entry, card() if c == "default" else c,
                                        **{"role": "required", "policy_revision": REV, "head_sha": SHA,
                                           "round_identity": IDENTITY, **kw})


class TestSpecialistReviewerState(unittest.TestCase):
    def test_verdicts(self):
        for verdict in ("pass", "reject", "inconclusive"):
            self.assertEqual(rstate(c=card(verdict)), verdict)
        self.assertEqual(rstate(c=card(head_sha=None, metadata={**card()["metadata"], "head_sha": SHA.upper()})),
                         "pass")

    def test_lifecycle_states_in_order(self):
        self.assertEqual(rstate({**ENTRY, "card_id": None}, None), "not_started")
        self.assertEqual(rstate({**ENTRY, "card_id": ""}), "not_started")
        self.assertEqual(rstate(c=None), "missing")
        for status in ("ready", "running", "blocked", "todo", None):
            self.assertEqual(rstate(c=card(status=status)), "pending", status)
        for status, outcome in (("archived", "completed"), ("cancelled", "completed"), ("done", "crashed"),
                                ("done", None), ("done", "blocked")):
            self.assertEqual(rstate(c=card(status=status, outcome=outcome)), "crashed", (status, outcome))

    def test_malformed_results_and_identities(self):
        meta = card()["metadata"]
        bad_meta = [None, "pass", [], {k: v for k, v in meta.items() if k != "reason"},
                    {k: v for k, v in meta.items() if k != "findings"}, {**meta, "reviewer_id": "other"},
                    {**meta, "head_sha": OTHER}, {**meta, "head_sha": SHA[:12]}, {**meta, "verdict": "PASS"},
                    {**meta, "verdict": "fail"}, {**meta, "reason": " \n"}, {**meta, "reason": 1},
                    {**meta, "findings": "x"}, {**meta, "findings": [1]}]
        for m in bad_meta:
            self.assertEqual(rstate(c=card(metadata=m)), "malformed", m)
        stamp = card()["stamp"]
        for s in (None, {**stamp, "reviewer_id": "other"}, {**stamp, "role": "advisory"},
                  {**stamp, "policy_revision": None}, {**stamp, "brief_sha256": "0" * 64}):
            self.assertEqual(rstate(c=card(stamp=s)), "malformed", s)
        for phase in ("verify-code", "verify-behavior", None):
            self.assertEqual(rstate(c=card(phase=phase)), "malformed", phase)
        self.assertEqual(rstate({**ENTRY, "role": "advisory"}), "malformed")
        self.assertEqual(rstate(head_sha=OTHER), "malformed")
        self.assertEqual(rstate(policy_revision=None), "malformed")
        for key, value in (("repo", "acme/other"), ("workstream", "ws2"), ("target", ("change", 22, None, SHA)),
                           ("round_id", "d_2"), ("round_id", None)):
            self.assertEqual(rstate(c=card(identity={**IDENTITY, key: value})), "malformed", key)
        self.assertEqual(rstate(c=card(identity=None)), "malformed")
        self.assertEqual(rstate(c=card(identity={}), round_identity={}), "malformed")  # an empty binding never matches


def gate(**over: Any) -> lg.SpecialistDecision:
    args: dict[str, Any] = {
        "evidence_error": None, "policy_revision": REV, "reviewers": (("sdk", "required"), ("maint", "advisory")),
        "round_": {"policy_revision": REV, "head_sha": SHA, "base_branch": "main"}, "live_head": SHA,
        "target_base": "main", "reviewer_states": {"sdk": "pass", "maint": "reject"}, "countersigned": False}
    return lg.specialist_gate(**{**args, **over})


class TestSpecialistGate(unittest.TestCase):
    def test_required_pass_ignores_advisory(self):
        d = gate()
        self.assertEqual((d.state, d.reason, d.failing, d.countersignable),
                         ("pass", "every required specialist reviewer passed", (), False))
        self.assertEqual(d.reviewers, (("sdk", "required", "pass"), ("maint", "advisory", "reject")))
        for advisory in ("pending", "not_started", "crashed", "inconclusive", "malformed", "missing"):
            self.assertEqual(gate(reviewer_states={"sdk": "pass", "maint": advisory}).state, "pass", advisory)

    def test_not_applicable_only_without_required_reviewers_on_both_sides(self):
        none = {"policy_revision": None, "reviewers": (("maint", "advisory"),)}
        self.assertEqual(gate(**none, round_=None).state, "not_applicable")
        self.assertEqual(gate(**none, round_={"policy_revision": None, "head_sha": OTHER, "base_branch": None}).state,
                         "not_applicable")
        self.assertEqual(gate(**none, round_=None).reviewers, (("maint", "advisory", "missing"),))
        # Removing the last required reviewer stales a round verified under the old revision.
        removed = gate(**none)
        self.assertEqual(removed.state, "blocked")
        self.assertIn("the required policy revision changed since this round", removed.reason)

    def test_evidence_error_blocks_first(self):
        d = gate(evidence_error="trail.db could not be read", policy_revision=None, reviewers=(), round_=None)
        self.assertEqual((d.state, d.reason), ("blocked", "specialist review evidence is unusable: trail.db could not "
                                                          "be read"))

    def test_untracked_change_is_missing(self):
        d = gate(round_=None)
        self.assertEqual(d.state, "blocked")
        self.assertEqual(d.reviewers, (("sdk", "required", "missing"), ("maint", "advisory", "missing")))
        self.assertEqual(d.reason, "no tracked Verify round for this target: sdk is missing: "
                                   "run a full Verify of this exact head")

    def test_stale_rounds(self):
        rnd = {"policy_revision": REV, "head_sha": SHA, "base_branch": "main"}
        for over, needle in (({"round_": {**rnd, "policy_revision": "f" * 64}}, "required policy revision changed"),
                             ({"round_": {**rnd, "policy_revision": None}}, "required policy revision changed"),
                             ({"live_head": OTHER}, f"is not the live head {OTHER}"),
                             ({"live_head": None}, "is not the live head unknown"),
                             ({"round_": {**rnd, "head_sha": None}}, "its head none"),
                             ({"target_base": "release"}, "is not the target base release"),
                             ({"target_base": None}, "is not the target base unknown"),
                             ({"round_": {**rnd, "base_branch": None}, "target_base": None}, "its base none"),
                             ({"round_": {**rnd, "base_branch": ""}, "target_base": ""}, "its base none")):
            d = gate(**over)
            self.assertEqual(d.state, "blocked", over)
            self.assertIn(needle, d.reason, over)
            self.assertEqual({st for _, _, st in d.reviewers}, {"stale"}, over)
            self.assertFalse(d.countersignable, over)
        self.assertEqual(gate(live_head=SHA.upper()).state, "pass")

    def test_hold_states_block_and_are_not_countersignable(self):
        for st in ("pending", "not_started", "missing", "crashed", "malformed", "stale"):
            d = gate(reviewer_states={"sdk": st}, countersigned=True)
            self.assertEqual((d.state, d.countersignable, d.failing), ("blocked", False, ()), st)
            self.assertIn(f"sdk is {st}: {lg.SPECIALIST_ACTIONS[st]}", d.reason)
        self.assertEqual(gate(reviewer_states={}).reviewers[0], ("sdk", "required", "missing"))

    def test_failing_verdicts_block_until_countersigned(self):
        two = (("sdk", "required"), ("api", "required"), ("maint", "advisory"))
        states = {"sdk": "reject", "api": "inconclusive", "maint": "pending"}
        d = gate(reviewers=two, reviewer_states=states)
        self.assertEqual((d.state, d.failing, d.countersignable), ("blocked", ("sdk", "api"), True))
        self.assertEqual(d.reason, "required specialist review blocks: sdk is reject: address its findings and "
                                   "re-verify; api is inconclusive: supply the missing evidence and re-verify")
        signed = gate(reviewers=two, reviewer_states=states, countersigned=True)
        self.assertEqual((signed.state, signed.failing, signed.countersignable), ("countersigned", ("sdk", "api"), True))
        mixed = gate(reviewers=two, reviewer_states={**states, "api": "pending"}, countersigned=True)
        self.assertEqual((mixed.state, mixed.failing, mixed.countersignable), ("blocked", ("sdk",), False))
        self.assertTrue(gate(reviewers=two, reviewer_states={"sdk": "pass", "api": "reject"}).countersignable)


class TestSpecialistRefusalText(unittest.TestCase):
    def test_merge_refusal_names_the_specialist_reason(self):
        decision = lg.GateDecision(False, "specialist_review", "base reason")
        res = lg.merge_refusal(decision, {}, 7, expected_head_sha=SHA, allow_patch_continuity=False,
                               verify_refusal="verify", specialist_reason="sp reason")
        self.assertEqual((res["check"], res["error"]), ("specialist_review", "PR #7: sp reason"))
        res = lg.merge_refusal(decision, {}, 7, expected_head_sha=SHA, allow_patch_continuity=False)
        self.assertEqual(res["error"], "PR #7: base reason")
        policy = lg.GateDecision(False, "merge_policy", "consent")
        res = lg.merge_refusal(policy, {}, 7, expected_head_sha=SHA, allow_patch_continuity=False,
                               specialist_reason="sp reason")
        self.assertEqual(res["error"], "PR #7: consent")


if __name__ == "__main__":
    unittest.main()
