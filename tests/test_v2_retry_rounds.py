"""`/v2` retry history regressions (sidebar retries Unit 1): one round plan (`metrics.workstream_summary.evidence`)
attributes each round's Mechanical receipts and decides the current status, and every round's mark is folded from its
own recorded evidence. Each test pins one reviewed failure mode of the projection, oldest round first."""

from __future__ import annotations

import sys
import unittest
from typing import Any, Optional
from unittest import mock

from tests._env import PLUGIN_ROOT

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.metrics.workstream_summary import evidence as ev  # noqa: E402
from factonio.projections import unit_history as uh  # noqa: E402
from tests.test_v2_retry_history import _decided, _plan, _receipt, _reviewer, _run, _unit  # noqa: E402
from tests.test_v2_workstreams import OTHER_SHA, PANEL, SHA, T0, _card, _gate, _pr, _verified_pr_unit  # noqa: E402

THIRD_SHA = "c" * 40


def _mech(unit: dict[str, Any], i: int = 0) -> Any:
    return unit["rounds"][i]["mechanical"]


def _states(mech: Optional[dict[str, Any]]) -> tuple[Any, list[Any]]:
    return (mech["state"], [r["state"] for r in mech["earlier_runs"]]) if mech else (None, [])


class TestReceiptIdentity(unittest.TestCase):
    """Distinct executions are told apart by decision id and trail order, never by timestamp."""

    def test_equal_time_receipts_stay_distinct_earlier_runs_in_the_current_and_an_earlier_round(self):
        fail, ok = _receipt(T0 + 50, "fail", decision="d1"), _receipt(T0 + 50, decision="d2")
        unit = _unit(_verified_pr_unit(), receipts=[fail, ok])
        self.assertEqual((_states(_mech(unit)), unit["retry_summary"]["reruns"]), (("pass", ["fail"]), 1))
        retried = [*_verified_pr_unit(), _card("t_b2", "build", "running", T0 + 1000, pr=_pr(head=OTHER_SHA))]
        unit = _unit(retried, receipts=[fail, ok])
        self.assertEqual((_states(_mech(unit)), _mech(unit, 1), unit["retry_summary"]["reruns"]),
                         (("pass", ["fail"]), None, 1))

    def test_a_live_run_starting_at_the_recorded_finish_replaces_it_and_keeps_it_as_an_earlier_run(self):
        fail, live = _receipt(T0 + 50, "fail", decision="d1"), _receipt(T0 + 50, decision="", live=True)
        unit = _unit(_verified_pr_unit(), receipts=[fail, live])
        self.assertEqual((_states(_mech(unit)), unit["spine"][1], unit["retry_summary"]["reruns"]),
                         (("running", ["fail"]), "running", 1))

    def test_a_duplicated_decision_id_is_one_execution(self):
        fail, ok = _receipt(T0 + 40, "fail", decision="d1"), _receipt(T0 + 50, decision="d2")
        unit = _unit(_verified_pr_unit(), receipts=[fail, fail, ok])
        self.assertEqual((_states(_mech(unit)), unit["retry_summary"]["reruns"]), (("pass", ["fail"]), 1))


class TestAttribution(unittest.TestCase):
    """Only the round's own repository, target, Build window and heads attribute a receipt."""

    def test_a_foreign_revisions_receipt_never_masks_the_eligible_live_run(self):
        live = _receipt(T0 + 65, decision="", live=True)
        foreign = _receipt(T0 + 80, "fail", decision="d2", head=OTHER_SHA)
        unit = _unit(_verified_pr_unit(), receipts=[_receipt(T0 + 50, decision="d1"), foreign, live],
                     meta={"mechanical_verifications": [foreign]})
        self.assertEqual((unit["spine"][1], _states(_mech(unit))), ("running", ("running", ["pass"])))

    def test_the_current_receipt_decides_status_readiness_and_the_round_alike(self):
        bad, other = _receipt(T0 + 50, "fail", decision="d1"), _receipt(T0 + 80, decision="d2", head=OTHER_SHA)
        unit = _unit(_verified_pr_unit(), receipts=[bad, other], meta={"mechanical_verifications": [other],
                                                                       "change_gates": [_gate()]})
        self.assertEqual((unit["spine"][1], _states(_mech(unit)), unit["state"]), ("fail", ("fail", []), "attention"))
        self.assertFalse(unit["merge_gate"]["ready_to_land"])

    def test_a_build_without_a_known_creation_or_one_repository_attributes_nothing(self):
        ok = _receipt(T0 + 50, decision="d1")
        cards = _verified_pr_unit()
        unknown = _unit([{**cards[0], "created_at": None}, *cards[1:]], {}, receipts=[ok])
        self.assertEqual((unknown["spine"][1], _mech(unknown)), ("pending", None))
        mixed = [cards[0], {**cards[1], "pr": {**_pr(), "repo": "other/api"}}, cards[2]]
        self.assertIsNone(_mech(_unit(mixed, receipts=[ok])))

    def test_an_in_place_restart_keeps_the_receipt_of_its_earlier_run_head(self):
        cards = [_card("t_b1", "build", "done", T0, pr=_pr()),
                 _card("t_vc", "verify-code", "done", T0 + 100, pr=_pr(), parents=["t_b1"], verdict="pass")]
        runs = {"t_b1": [_run(T0 + 1, T0 + 10, head_sha=OTHER_SHA), _run(T0 + 20, T0 + 30, head_sha=SHA)],
                "t_vc": [_run(T0 + 101, T0 + 104)]}
        unit = _unit(cards, runs, receipts=[_receipt(T0 + 15, decision="d1", head=OTHER_SHA),
                                            _receipt(T0 + 50, decision="d2")])
        self.assertEqual((_states(_mech(unit)), unit["retry_summary"]["reruns"]), (("pass", ["pass"]), 2))
        self.assertNotIn("head_sha", unit["rounds"][0]["cards"][0]["earlier_runs"][0])

    def test_attribution_is_one_pass_over_receipts_however_many_rounds(self):
        for n in (16, 64):
            plan = _plan([[_card(f"t_b{i}", "build", "done", T0 + 10 * i, pr=_pr())] for i in range(n)])
            index = ev.receipt_index([_receipt(T0 + 10 * i + 1, decision=f"d{i}") for i in range(n)])
            with mock.patch.object(ev, "ts_seconds", wraps=ev.ts_seconds) as parsed:
                found = ev.attribute(plan, index)
            self.assertEqual((parsed.call_count, sum(f.governing is not None for f in found)), (2 * n, n))


class TestGoverningChecks(unittest.TestCase):
    """A replaced Card or an earlier Panel's lane never governs a verdict, a mark or a head; board order breaks a
    same-second tie."""

    def test_a_replaced_verdict_is_never_displayed_or_folded(self):
        base = _verified_pr_unit()[:2]
        for status, verdicts in (("running", {}), ("done", {})):
            replacement = _card("t_vc2", "verify-code", status, T0 + 20, pr=_pr(), parents=["t_b1"])
            unit = _unit([*base, replacement], receipts=[_receipt(T0 + 50, decision="d1")])
            self.assertEqual(unit["rounds"][0]["verdicts"], verdicts)
            self.assertNotEqual(unit["retry_summary"]["rounds"], ["pass"])

    def test_a_same_second_tie_is_broken_by_board_order(self):
        b = _card("t_b1", "build", "done", T0, pr=_pr())
        for first, second in (("t_z", "t_a"), ("t_a", "t_z")):
            checks = [_card(first, "verify-code", "done", T0 + 10, pr=_pr(), parents=["t_b1"], verdict="reject",
                            seq=1),
                      _card(second, "verify-code", "done", T0 + 10, pr=_pr(), parents=["t_b1"], verdict="pass", seq=2)]
            unit = _unit([b, *checks], receipts=[_receipt(T0 + 50, decision="d1")])
            superseded = {c["id"] for c in unit["rounds"][0]["cards"] if c["superseded"]}
            self.assertEqual((superseded, unit["rounds"][0]["verdicts"], unit["spine"][2]),
                             ({first}, {"verify-code": "pass"}, "pass"))

    def test_an_earlier_rejected_panel_never_contaminates_the_active_one(self):
        b = _card("t_b1", "build", "done", T0, pr=_pr())
        old = _card("t_old", "verify-code", "done", T0 + 5, pr=_pr(head=OTHER_SHA), parents=["t_b1"],
                    verdict="reject", panel_id="vp_old", vendor="openai", panel_vendor="openai")
        lanes = [_card(f"t_l{i}", "verify-code", "done", T0 + 10 + i, pr=_pr(), parents=["t_b1"], verdict="pass",
                       panel_id=PANEL, vendor=v, panel_vendor=v) for i, v in enumerate(("openai", "anthropic"))]
        consensus = {"id": "d_con", "decision": "verify_panel_consensus", "result": "pass", "is_superseded": False,
                     "ts": "2026-01-01T00:00:00+00:00", "evidence": {"panel_id": PANEL, "lanes": ["t_l0", "t_l1"]}}
        unit = _unit([b, old, *lanes], receipts=[_receipt(T0 + 50, decision="d1")],
                     meta={"governing_trail": [consensus]})
        self.assertEqual((unit["spine"][2], unit["rounds"][0]["verdicts"], _mech(unit)["state"]),
                         ("pass", {"verify-code": "pass"}, "pass"))
        self.assertEqual(len(unit["rounds"][0]["cards"]), 4)  # every lane stays disclosed


class TestRecordedSpecialistRounds(unittest.TestCase):
    """Each specialist round keeps its own recorded result; the live gate caps only the current round."""

    def _rounds(self, review: dict[str, Any], head: str = OTHER_SHA) -> list[Optional[str]]:
        cards = [_card("t_b1", "build", "done", T0, pr=_pr()),
                 _card("t_b2", "build", "done", T0 + 1000, pr=_pr(head=head))]
        return uh.specialist_marks(review, _plan([cards[:1], cards[1:]]))

    def test_a_later_rerun_never_backfills_an_earlier_round(self):
        first = {"id": "d_r1", "index": 1, "ts": "x", "head_sha": SHA}
        later = {"id": "d_r2", "index": 2, "ts": None, "head_sha": SHA}
        review = {**_decided("pass", [_reviewer("sec", "required", "pass")])["review"], "round": later,
                  "history": [{**first, "reviewers": [_reviewer("sec", "required", "reject")]}]}
        self.assertEqual(self._rounds(review, head=SHA), ["fail", "fail"])  # unplaced: both may hold it, never pass

    def test_a_blocked_live_gate_never_lets_the_current_round_read_pass(self):
        for state in ("blocked", "mystery"):
            review = _decided(state, [_reviewer("sec", "required", "pass")])["review"]
            self.assertEqual(self._rounds(review)[-1], "warn", state)
        self.assertIsNone(self._rounds(_decided("pass", [_reviewer("sec", "required", "pass")])["review"])[-1])

    def test_a_required_hold_shows_on_the_fourth_pip_without_a_fresh_snapshot_and_unknown_states_hold(self):
        for gates, state in (([], "blocked"), ([_gate(OTHER_SHA)], "blocked"), ([_gate(check="running")], "blocked"),
                             ([_gate()], "mystery")):
            unit = _unit(_verified_pr_unit(), meta={"change_gates": gates},
                         specialist_reviews={"pr:acme/api#7": _decided(state, [_reviewer("s", "required", "pass")])})
            self.assertEqual(unit["spine"][3], "warn", (gates, state))

    def test_specialist_marks_scale_linearly_for_shared_and_distinct_heads(self):
        from collections.abc import Sequence
        from datetime import datetime, timezone

        class _CountingPlan(Sequence[Any]):
            def __init__(self, items: list[Any]):
                self._items, self.reads = items, 0

            def __len__(self) -> int:
                return len(self._items)

            def __getitem__(self, idx: Any) -> Any:
                self.reads += 1
                return self._items[idx]

            def __iter__(self):
                for item in self._items:
                    self.reads += 1
                    yield item

        for shared in (True, False):
            n = 128
            heads = [SHA if shared else f"{i + 1:040x}" for i in range(n)]
            plan = _CountingPlan(_plan([[_card(f"t_b{i}", "build", "done", T0 + i * 100, pr=_pr(head=heads[i]))]
                                        for i in range(n)]))
            history = [{"id": f"d_r{i}", "index": i + 1, "head_sha": heads[i],
                        "ts": datetime.fromtimestamp(T0 + i * 100 + 10, tz=timezone.utc).isoformat(),
                        "reviewers": [_reviewer("sec", "required", "pass")]} for i in range(n)]
            review = {**_decided("pass", [_reviewer("sec", "required", "pass")])["review"], "round": history[-1],
                      "history": history}
            marks = uh.specialist_marks(review, plan)
            self.assertEqual(marks, [None] * n)
            self.assertLessEqual(plan.reads, 4 * n, f"quadratic reads for shared={shared}: {plan.reads}")

    def test_later_result_backfill_picks_earliest_later_round_and_preserves_unplaced_worst_mark(self):
        from datetime import datetime, timezone

        plan = _plan([[_card("t_b0", "build", "done", T0, pr=_pr(head=SHA))],
                      [_card("t_b1", "build", "done", T0 + 100, pr=_pr(head=SHA))],
                      [_card("t_b2", "build", "done", T0 + 200, pr=_pr(head=SHA))]])
        history = [{"id": "d_r1", "index": 1, "head_sha": SHA,
                    "ts": datetime.fromtimestamp(T0 + 150, tz=timezone.utc).isoformat(),
                    "reviewers": [_reviewer("sec", "required", "inconclusive")]},
                   {"id": "d_r2", "index": 2, "head_sha": SHA,
                    "ts": datetime.fromtimestamp(T0 + 250, tz=timezone.utc).isoformat(),
                    "reviewers": [_reviewer("sec", "required", "pass")]}]
        review = {**_decided("pass", [_reviewer("sec", "required", "pass")])["review"], "round": history[-1],
                  "history": history}
        self.assertEqual(uh.specialist_marks(review, plan), ["warn", "warn", None])

    def test_in_place_restart_does_not_reuse_superseded_head_specialist_review_for_governing_head(self):
        from datetime import datetime, timezone
        from tests.test_v2_retry_history import _run

        cards = [_card("t_b1", "build", "done", T0, pr=_pr(head=OTHER_SHA)),
                 _card("t_c2", "verify-code", "done", T0 + 100, pr=_pr(head=OTHER_SHA), parents=["t_b1"], verdict="pass")]
        runs = {"t_b1": [_run(T0 + 1, T0 + 20, head_sha=SHA), _run(T0 + 50, T0 + 90, head_sha=OTHER_SHA)],
                "t_c2": [_run(T0 + 101, T0 + 110, head_sha=OTHER_SHA)]}
        review = _decided("blocked", [_reviewer("sec", "required", "stale")])
        review["live_head"] = OTHER_SHA
        review["review"]["round"]["ts"] = datetime.fromtimestamp(T0 + 30, timezone.utc).isoformat()
        review["review"]["history"] = [{**review["review"]["round"],
                                        "reviewers": [_reviewer("sec", "required", "pass")]}]
        receipt = _receipt(T0 + 95, decision="d_b", head=OTHER_SHA)
        before = _unit(cards, runs, receipts=[receipt], specialist_reviews={"pr:acme/api#7": review})
        third = "c" * 40
        cards_after = [*cards, _card("t_b3", "build", "done", T0 + 1000, pr=_pr(head=third)),
                       _card("t_c3", "verify-code", "done", T0 + 1100, pr=_pr(head=third), parents=["t_b3"],
                             verdict="pass")]
        later = _decided("pass", [{**_reviewer("sec", "required", "pass"), "head_sha": third}])
        later["live_head"] = third
        later["review"]["history"] = review["review"]["history"]
        later["review"]["round"] = {**later["review"]["round"], "id": "d_round_c", "index": 2, "head_sha": third,
                                    "ts": datetime.fromtimestamp(T0 + 1050, timezone.utc).isoformat()}
        after = _unit(cards_after, runs, receipts=[receipt, _receipt(T0 + 1090, decision="d_c", head=third)],
                      specialist_reviews={"pr:acme/api#7": later})
        self.assertEqual(before["retry_summary"]["rounds"], ["warn"])
        self.assertEqual(after["retry_summary"]["rounds"], ["warn", "pass"])

    def test_historical_countersign_check_scales_linearly_without_prefix_copies(self):
        from datetime import datetime, timezone
        from unittest import mock
        from factonio.metrics.workstream_summary import units as mu

        for verdict, with_cs in (("reject", False), ("inconclusive", False), ("reject", True)):
            with self.subTest(verdict=verdict, with_cs=with_cs):
                n = 64
                cards, rows = [], []
                for i in range(n):
                    bid, cid = f"t_b{i}", f"t_c{i}"
                    cards.extend([_card(bid, "build", "done", T0 + 100 * i, pr=_pr()),
                                  _card(cid, "verify-code", "done", T0 + 100 * i + 10, pr=_pr(), parents=[bid],
                                        verdict=verdict)])
                    if with_cs and i < n - 1:
                        rows.append({"id": f"d_cs{i}", "decision": "countersign_rejection", "actor": "cli",
                                     "result": "countersigned", "is_superseded": False,
                                     "ts": datetime.fromtimestamp(T0 + 100 * i + 20, timezone.utc).isoformat(),
                                     "evidence": {"schema_version": 1, "repo": "acme/api", "change_id": 7,
                                                  "head_sha": SHA, "verify_card_ids": [cid], "panel_id": None}})
                buckets: list[int] = []
                orig = mu._matching_countersign

                def spy(change, failing, bucket, _orig=orig, _buckets=buckets):
                    _buckets.append(len(bucket))
                    return _orig(change, failing, bucket)

                with mock.patch.object(mu, "_matching_countersign", side_effect=spy):
                    unit = _unit(cards, meta={"governing_trail": rows})
                marks = unit["retry_summary"]["rounds"]
                if not with_cs:
                    self.assertEqual(buckets, [])
                    self.assertEqual(marks, [("fail" if verdict == "reject" else "warn")] * n)
                else:
                    self.assertEqual(marks, ["warn"] * (n - 1) + ["fail"])
                    self.assertLessEqual(sum(buckets), 3 * n)

    def test_recorded_rounds_signed_membership_scales_linearly(self):
        from datetime import datetime, timezone
        from factonio.repos.specialist_gate import SIGNED_ROUNDS

        class _Counted(str):
            eqs = 0
            __hash__ = str.__hash__

            def __eq__(self, other):
                _Counted.eqs += 1
                return super().__eq__(other)

        n = 64
        cards, receipts, history = [], [], []
        for i in range(n):
            bid = f"t_b{i}"
            cards.extend([_card(bid, "build", "done", T0 + 100 * i, pr=_pr()),
                          _card(f"t_c{i}", "verify-code", "done", T0 + 100 * i + 10, pr=_pr(), parents=[bid],
                                verdict="pass")])
            receipts.append(_receipt(T0 + 100 * i + 20, decision=f"d_m{i}"))
            history.append({"id": f"d_r{i}", "index": i + 1, "head_sha": SHA,
                            "ts": datetime.fromtimestamp(T0 + 100 * i + 30, timezone.utc).isoformat(),
                            "reviewers": [_reviewer("sec", "required", "reject")]})
        review = _decided("countersigned", [_reviewer("sec", "required", "reject")])
        review["review"].update(round=history[-1], history=history, **{SIGNED_ROUNDS: [_Counted(h["id"]) for h in history]})
        _Counted.eqs = 0
        unit = _unit(cards, receipts=receipts, specialist_reviews={"pr:acme/api#7": review})
        self.assertEqual(unit["retry_summary"]["rounds"], ["warn"] * n)
        self.assertLessEqual(_Counted.eqs, 2 * n)

    def test_builtin_countersign_index_is_built_once_per_workstream(self):
        from datetime import datetime, timezone
        from unittest import mock
        from factonio.metrics.workstream_summary import units as mu
        from factonio.projections import workstreams as ws
        from tests.test_v2_workstreams import _facts

        n = 32
        cards, rows = [], []
        for i in range(n):
            pr = _pr(number=7 + i)
            bid, cid, nxt = f"t_b{i}", f"t_c{i}", f"t_n{i}"
            cards.extend([_card(bid, "build", "done", T0, pr=pr),
                          _card(cid, "verify-code", "done", T0 + 10, pr=pr, parents=[bid], verdict="reject"),
                          _card(nxt, "build", "running", T0 + 1000, pr=pr)])
            rows.append({"id": f"d_cs{i}", "decision": "countersign_rejection", "actor": "cli",
                         "result": "countersigned", "is_superseded": False,
                         "ts": datetime.fromtimestamp(T0 + 20, timezone.utc).isoformat(),
                         "evidence": {"schema_version": 1, "repo": "acme/api", "change_id": 7 + i,
                                      "head_sha": SHA, "verify_card_ids": [cid], "panel_id": None}})
        visits: list[int] = []
        orig = mu._index_countersigns

        def spy(items):
            visits.append(len(items))
            return orig(items)

        with mock.patch.object(mu, "_index_countersigns", side_effect=spy):
            detail = ws.project_workstream(_facts(cards, meta={"governing_trail": rows}))
        self.assertEqual(len(detail["units"]), n)
        self.assertTrue(all(u["retry_summary"]["rounds"] == ["warn", "running"] for u in detail["units"]))
        self.assertEqual(visits, [n])

    def test_unreviewed_middle_round_between_required_specialist_passes_stays_warn(self):
        from datetime import datetime, timezone

        third = "c" * 40
        cards, receipts = [], []
        for i, head in enumerate((SHA, OTHER_SHA, third)):
            bid = f"t_b{i}"
            cards.extend([_card(bid, "build", "done", T0 + i * 1000, pr=_pr(head=head)),
                          _card(f"t_c{i}", "verify-code", "done", T0 + i * 1000 + 100, pr=_pr(head=head),
                                parents=[bid], verdict="pass")])
            receipts.append(_receipt(T0 + i * 1000 + 120, decision=f"d_m{i}", head=head))
        for a_offset in (150, 1050):
            with self.subTest(a_offset=a_offset):
                a_round = {"id": "d_a", "index": 1, "head_sha": SHA, "base_branch": "main",
                           "policy_revision": "e" * 64, "pr_number": 7, "rostered": True,
                           "ts": datetime.fromtimestamp(T0 + a_offset, timezone.utc).isoformat()}
                c_round = {**a_round, "id": "d_c", "index": 2, "head_sha": third,
                           "ts": datetime.fromtimestamp(T0 + 2050, timezone.utc).isoformat()}
                before_rev = _decided("blocked", [{**_reviewer("sec", "required", "stale"), "head_sha": SHA}])
                before_rev["live_head"] = OTHER_SHA
                before_rev["review"].update(round=a_round,
                                            history=[{**a_round, "reviewers": [_reviewer("sec", "required", "pass")]}])
                after_rev = _decided("pass", [{**_reviewer("sec", "required", "pass"), "head_sha": third}])
                after_rev["live_head"] = third
                after_rev["review"].update(round=c_round,
                                           history=[{**a_round, "reviewers": [_reviewer("sec", "required", "pass")]}])
                before = _unit(cards[:4], receipts=receipts[:2], specialist_reviews={"pr:acme/api#7": before_rev})
                after = _unit(cards, receipts=receipts, specialist_reviews={"pr:acme/api#7": after_rev})
                # A's pass recorded inside B's Build window belongs to no round: it never clears A.
                first = "pass" if a_offset == 150 else "warn"
                self.assertEqual(before["retry_summary"]["rounds"], [first, "warn"])
                self.assertEqual(after["retry_summary"]["rounds"], [first, "warn", "pass"])

    def test_historical_countersign_avoids_per_card_supersession_scans_as_same_round_reruns_grow(self):
        from datetime import datetime, timezone
        from unittest import mock
        from factonio.metrics.workstream_summary import units as mu
        from factonio.projections import unit_history as uh, workstreams as ws
        from tests.test_v2_workstreams import _facts

        for phase, verdict in (("verify-code", "reject"), ("verify-behavior", "inconclusive")):
            with self.subTest(phase=phase, verdict=verdict):
                n = 64
                cards = [_card("t_b", "build", "done", T0, pr=_pr())]
                for i in range(n):
                    cards.append(_card(f"t_c{i}", phase, "done", T0 + 10 + i, pr=_pr(), parents=["t_b"],
                                       verdict=verdict))
                cards.extend([_card("t_pass", phase, "done", T0 + n + 20, pr=_pr(), parents=["t_b"], verdict="pass"),
                              _card("t_next", "build", "ready", T0 + n + 30, pr=_pr())])
                rows = [{"id": "d_cs0", "decision": "countersign_rejection", "actor": "cli",
                         "result": "countersigned", "is_superseded": False,
                         "ts": datetime.fromtimestamp(T0 + 15, timezone.utc).isoformat(),
                         "evidence": {"schema_version": 1, "repo": "acme/api", "change_id": 7,
                                      "head_sha": SHA, "verify_card_ids": ["t_c0"], "panel_id": None}}]
                state = [False, 0]
                orig_sup = mu._is_superseded_in_unit
                orig_hist = uh.countersigned_rounds

                def spy_sup(card, unit_cards, _orig=orig_sup, _state=state):
                    if _state[0]:
                        _state[1] += 1
                    return _orig(card, unit_cards)

                def spy_hist(*a, _orig=orig_hist, _state=state, **kw):
                    _state[0] = True
                    try:
                        return _orig(*a, **kw)
                    finally:
                        _state[0] = False

                with mock.patch.object(mu, "_is_superseded_in_unit", side_effect=spy_sup), \
                        mock.patch.object(uh, "countersigned_rounds", side_effect=spy_hist):
                    detail = ws.project_workstream(_facts(cards, meta={"governing_trail": rows}))
                self.assertEqual(state[1], 0)
                self.assertEqual(detail["units"][0]["retry_summary"]["reruns"], n)

    def test_ai_stage_timing_avoids_quadratic_panel_lane_identity_scans(self):
        import dis
        import types
        from factonio.projections import workstream_units as wu, workstreams as ws
        from tests.test_v2_workstreams import PANEL, _facts

        def _codes(code):
            yield code
            for v in code.co_consts:
                if isinstance(v, types.CodeType):
                    yield from _codes(v)

        watched = {c for c in _codes(wu._ai_stage.__code__)
                   if any(i.opname == "IS_OP" for i in dis.get_instructions(c))}
        self.assertEqual(watched, set())
        for phase in ("verify-code", "verify-behavior"):
            with self.subTest(phase=phase):
                n = 64
                cards = [_card("t_b1", "build", "done", T0, pr=_pr())]
                for i in range(n):
                    vendor = "openai" if i % 2 else "anthropic"
                    cards.append(_card(f"t_l{i}", phase, "done", T0 + i + 10, pr=_pr(), parents=["t_b1"],
                                       verdict="pass", panel_id=PANEL, panel_vendor=vendor, vendor=vendor))
                attempts = ws.card_attempts(cards, {c["id"]: [(c["created_at"] + 1, c["created_at"] + 4)]
                                                    for c in cards})
                detail = ws.project_workstream(_facts(cards, attempts=attempts))
                self.assertEqual(detail["units"][0]["stage_flow"][2]["status"], "pending")
                self.assertIsNotNone(detail["units"][0]["stage_flow"][2]["started_ms"])
                self.assertIsNotNone(detail["units"][0]["stage_flow"][2]["ended_ms"])
                self.assertEqual(len(detail["units"][0]["rounds"][0]["cards"]), n + 1)

    def test_later_specialist_pass_against_different_base_does_not_repaint_earlier_round(self):
        from datetime import datetime, timezone

        for mode, variant in (("pr", "explicit-mismatch"), ("pr", "unknown-pr-base"),
                              ("local", "explicit-mismatch"), ("local", "conflicting-sources"),
                              ("local", "review-base-missing"), ("pr", "unreviewed-first-distinct-head"),
                              ("local", "unreviewed-first-distinct-head")):
            with self.subTest(mode=mode, variant=variant):
                cards, field = [], ("local_target" if mode == "local" else "pr")
                for i, base in enumerate(("main", "release")):
                    if mode == "local":
                        ref = {"repo": "acme/api", "branch": "topic", "head_sha": SHA, "base_branch": base}
                    elif variant == "unknown-pr-base":
                        ref = _pr()
                    else:
                        ref = {**_pr(), "base_branch": base}
                    code_ref = {**ref, "base_branch": "release"} if variant == "conflicting-sources" and i == 0 else ref
                    bid = f"t_b{i}"
                    cards.extend([_card(bid, "build", "done", T0 + i * 1000, **{field: ref}),
                                  _card(f"t_c{i}", "verify-code", "done", T0 + i * 1000 + 100,
                                        parents=[bid], verdict="pass", **{field: code_ref})])
                extra = {"target_mode": mode, "pr_number": 7 if mode == "pr" else None,
                         "branch": "topic" if mode == "local" else None}
                recs = [{**_receipt(T0 + 140, decision="d_old"), **extra},
                        {**_receipt(T0 + 150, decision="d_m0"), **extra},
                        {**_receipt(T0 + 1150, decision="d_m1"), **extra}]
                key = "local:topic" if mode == "local" else "pr:acme/api#7"
                before_rev = _decided("blocked", [_reviewer("sec", "required", "stale")])
                before_rev["review"]["round"] = None
                rev_base = None if variant == "review-base-missing" else "release"
                after_rev = _decided("pass", [_reviewer("sec", "required", "pass")])
                after_rev["target_base"] = rev_base or "release"
                after_rev["review"]["round"] = {
                    **after_rev["review"]["round"], "base_branch": rev_base,
                    "ts": datetime.fromtimestamp(T0 + 1150, timezone.utc).isoformat()}
                if variant == "unreviewed-first-distinct-head":
                    for c in cards[2:]:
                        c[field] = {**c[field], "head_sha": OTHER_SHA, "base_branch": "main"}
                    recs[-1]["head_sha"] = OTHER_SHA
                    after_rev["live_head"] = OTHER_SHA
                    after_rev["target_base"] = "main"
                    after_rev["review"]["round"].update(head_sha=OTHER_SHA, base_branch="main")
                    after_rev["review"]["reviewers"][0]["head_sha"] = OTHER_SHA
                before = _unit(cards[:2], receipts=recs[:2], specialist_reviews={key: before_rev})
                after = _unit(cards, receipts=recs, specialist_reviews={key: after_rev})
                self.assertEqual(before["retry_summary"]["rounds"], ["warn"])
                # The earlier round never clears; the current one reads its cleared live gate.
                self.assertEqual(after["retry_summary"]["rounds"], ["warn", "pass"])

    def test_recorded_base_stale_review_never_repaints_earlier_round(self):
        from datetime import datetime, timezone

        for mode, variant in (("pr", "unknown-pr-base"), ("local", "conflicting-sources"),
                              ("pr", "review-base-missing"), ("local", "explicit-mismatch")):
            with self.subTest(mode=mode, variant=variant):
                field = "local_target" if mode == "local" else "pr"
                ref = (_pr() if variant == "unknown-pr-base"
                       else {"repo": "acme/api", "branch": "topic", "head_sha": SHA, "base_branch": "release"}
                       if mode == "local" else {**_pr(), "base_branch": "release"})
                c_ref = {**ref, "base_branch": "main"} if variant == "conflicting-sources" else ref
                cards = [_card("t_b0", "build", "done", T0, **{field: ref}),
                         _card("t_c0", "verify-code", "done", T0 + 100, parents=["t_b0"], verdict="pass",
                               **{field: c_ref}),
                         _card("t_b1", "build", "done", T0 + 1000, **{field: ref}),
                         _card("t_c1", "verify-code", "done", T0 + 1100, parents=["t_b1"], verdict="pass",
                               **{field: ref})]
                extra = {"target_mode": mode, "pr_number": 7 if mode == "pr" else None,
                         "branch": "topic" if mode == "local" else None}
                recs = [{**_receipt(T0 + 140, decision="d_old"), **extra},
                        {**_receipt(T0 + 160, decision="d_0"), **extra},
                        {**_receipt(T0 + 1160, decision="d_1"), **extra}]
                key = "local:topic" if mode == "local" else "pr:acme/api#7"
                old = {"id": "d_r1", "index": 1, "head_sha": SHA, "policy_revision": "e" * 64, "pr_number": 7,
                       "base_branch": None if variant == "review-base-missing" else "main",
                       "ts": datetime.fromtimestamp(T0 + 150, timezone.utc).isoformat(),
                       "reviewers": [_reviewer("sec", "required", "pass")]}
                before_rev = _decided("blocked", [_reviewer("sec", "required", "stale")])
                before_rev["review"].update(round=old, history=[old])
                after_rev = _decided("pass", [_reviewer("sec", "required", "pass")])
                after_rev["review"]["round"] = {
                    **after_rev["review"]["round"], "index": 2, "base_branch": "release",
                    "ts": datetime.fromtimestamp(T0 + 1150, timezone.utc).isoformat()}
                after_rev["review"]["history"] = [old]
                before = _unit(cards[:2], receipts=recs[:2], specialist_reviews={key: before_rev})
                after = _unit(cards, receipts=recs, specialist_reviews={key: after_rev})
                self.assertEqual(before["retry_summary"]["rounds"], ["warn"])  # the live gate caps the current round
                # Base-less PR Cards: the live-only staleness was never recorded, so the round shows its recorded pass.
                self.assertEqual(after["retry_summary"]["rounds"],
                                 ["pass", "pass"] if variant == "unknown-pr-base" else ["warn", "pass"])

    def test_only_a_review_attributed_to_a_rounds_own_window_clears_it(self):
        from datetime import datetime, timezone

        def iso(t: float) -> str:
            return datetime.fromtimestamp(t, timezone.utc).isoformat()

        cards = [_card("t_b0", "build", "done", T0, pr=_pr()),
                 _card("t_b1", "build", "done", T0 + 1000, pr=_pr(head=OTHER_SHA))]
        plan = _plan([cards[:1], cards[1:]])
        own_b = {"head_sha": OTHER_SHA, "ts": iso(T0 + 1100), "index": 2, "reviewers": [_reviewer("sec", "required", "pass")]}
        # Round A's pass is before its Build, untimed, malformed, or recorded inside B's window: it never clears A.
        for ts in (iso(T0 - 10), None, "not a time", iso(T0 + 1050)):
            with self.subTest(ts=ts):
                a = {"head_sha": SHA, "ts": ts, "index": 1, "reviewers": [_reviewer("sec", "required", "pass")]}
                review = {"state": "pass", "round": own_b, "reviewers": own_b["reviewers"], "history": [a, own_b]}
                self.assertEqual(uh.specialist_marks(review, plan), ["warn", None])
        # Required reviewers that never recorded a round: a Build retry never clears the earlier round.
        unstarted = {"state": "blocked", "round": None, "history": [], "reviewers": [_reviewer("sec", "required", "not_started")]}
        self.assertEqual(uh.specialist_marks(unstarted, _plan([cards[:1]])), ["warn"])
        self.assertEqual(uh.specialist_marks(unstarted, plan), ["warn", "warn"])
        # A round's own attributed result is never repainted by unattributed evidence at its revision, and a
        # historical round never reads running.
        own_a = {"head_sha": SHA, "ts": iso(T0 + 100), "index": 1, "reviewers": [_reviewer("sec", "required", "pass")]}
        for state in ("reject", "inconclusive", "pending"):
            for ts in (iso(T0 - 10), None, "not a time", iso(T0 + 1050)):
                with self.subTest(state=state, ts=ts):
                    stray = {"head_sha": SHA, "ts": ts, "index": 3, "reviewers": [_reviewer("sec", "required", state)]}
                    review = {"state": "pass", "round": own_b, "reviewers": own_b["reviewers"],
                              "history": [own_a, stray, own_b]}
                    self.assertEqual(uh.specialist_marks(review, plan), [None, None])
        pending_later = {"state": "pass", "round": own_b, "reviewers": own_b["reviewers"],
                         "history": [{**own_b, "head_sha": SHA, "reviewers": [_reviewer("sec", "required", "pending")]}]}
        self.assertNotEqual(uh.specialist_marks(pending_later, plan)[0], "running")

    def test_a_later_round_on_another_base_never_changes_an_earlier_recorded_pass(self):
        from datetime import datetime, timezone

        def iso(t: float) -> str:
            return datetime.fromtimestamp(t, timezone.utc).isoformat()

        for same_head in (True, False):
            with self.subTest(same_head=same_head):
                head1 = SHA if same_head else OTHER_SHA
                cards = [_card("t_b0", "build", "done", T0, pr=_pr()),
                         _card("t_c0", "verify-code", "done", T0 + 100, parents=["t_b0"], verdict="pass", pr=_pr()),
                         _card("t_b1", "build", "done", T0 + 1000, pr=_pr(head=head1)),
                         _card("t_c1", "verify-code", "done", T0 + 1100, parents=["t_b1"], verdict="pass",
                               pr=_pr(head=head1))]
                recs = [_receipt(T0 + 140, decision="d_0"), {**_receipt(T0 + 1160, decision="d_1"), "head_sha": head1}]
                old = {"id": "d_r1", "index": 1, "head_sha": SHA, "policy_revision": "e" * 64, "pr_number": 7,
                       "base_branch": "main", "ts": iso(T0 + 150), "reviewers": [_reviewer("sec", "required", "pass")]}
                before_rev = _decided("pass", [_reviewer("sec", "required", "pass")])
                before_rev["review"].update(round=old, history=[old])
                after_rev = _decided("pass", [_reviewer("sec", "required", "pass")])
                after_rev["live_head"] = head1
                after_rev["review"].update(history=[old], round={**old, "id": "d_r2", "index": 2, "head_sha": head1,
                                                                 "base_branch": "release", "ts": iso(T0 + 1150)})
                before = _unit(cards[:2], receipts=recs[:1], specialist_reviews={"pr:acme/api#7": before_rev})
                after = _unit(cards, receipts=recs, specialist_reviews={"pr:acme/api#7": after_rev})
                self.assertEqual(before["retry_summary"], None)  # one clean round: no retry history to show
                self.assertEqual(after["retry_summary"]["rounds"], ["pass", "pass"])
                plan = _plan([cards[:2], cards[2:]])
                self.assertEqual(uh.specialist_marks(before_rev["review"], _plan([cards[:2]]))[0],
                                 uh.specialist_marks(after_rev["review"], plan)[0])


class TestBudget(unittest.TestCase):
    def test_used_is_the_stamped_entry_of_the_newest_counted_build_archived_runs_included(self):
        cards = [_card("t_b1", "build", "done", T0, pr=_pr()),
                 _card("t_b2", "build", "cancelled", T0 + 1000, pr=_pr(head=OTHER_SHA))]
        stamped = {"u-1": {"card_ids": ["t_b0", "t_b1"], "retries": 2}}
        unit = _unit(cards, meta={"units": stamped})
        self.assertEqual(unit["retry_summary"]["used"], 2)


if __name__ == "__main__":
    unittest.main()
