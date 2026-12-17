"""`/v2` specialist reviews (#471 Unit 6, `projections/specialists.py`): a Unit's ``specialist_review`` on
`GET /v2/workstreams/{workstream}`, the ``specialist_rejection`` inbox item, the policy on `GET /v2/repos` /
`GET /v2/repos/{slug}` and the `GET /status` capability.

Reviews are decided by `repos.specialist_gate` (the one evidence reader the gates use) over the request's read
snapshots; these tests pin that the served view equals that decision, carries the server's labels, tones and action
pins, fails closed and reads nothing for a Repository without a policy or roster."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import sys
import unittest
from typing import Any, Iterator
from unittest import mock

from tests import test_land_gate_wiring as lg
from tests import test_v2_workstreams as fx
from tests._env import PLUGIN_ROOT

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.projections import actions, memo  # noqa: E402
from factonio.projections import specialists as sp  # noqa: E402

API = fx.API
SHA, OTHER = lg.SHA, lg.OTHER
POLICY = lg.POLICY
WS = "t-sp"


def _build(pr: int = 21, head: str = SHA) -> dict[str, Any]:
    return {"id": f"t_b{pr}", "title": "[build] Unit", "status": "done", "skill": "factonio:build", "offset": 1,
            "meta": {"repo": lg.REPO, "pr_number": pr, "head_sha": head}}


def _snapshot(head: str = SHA, base: str = "main", pr: int = 21, state: str = "OPEN") -> None:
    from factonio.repos.pr_gate import capture_change_gate_snapshot
    from tests.test_mechanical_verify_dashboard import _gate_result

    capture_change_gate_snapshot(lg.REPO, pr, _gate_result(head_sha=head, base_branch=base, repo=lg.REPO,
                                                           state=state), source="change_gate")


class _Home(unittest.TestCase):
    """A registered ``acme/sample`` (owner context) with the two-reviewer policy, a Build of Change #21 at `SHA`
    and its open Merge Gate snapshot."""

    def setUp(self) -> None:
        lg.TestSpecialistReviewEvidence.setUp(self)  # type: ignore[arg-type]  # shared fixture setUp
        fx._fixtures()[1]._insert_cards(self.home / "kanban.db", WS, [_build()])
        _snapshot()

    def _client(self) -> Any:
        memo.clear()
        return fx._client()[1]

    def _unit(self) -> dict[str, Any]:
        res = self._client().get(f"{API}/v2/workstreams/{WS}")
        self.assertEqual(res.status_code, 200, res.text)
        [unit] = res.json()["units"]
        return unit

    def _inbox(self) -> list[dict[str, Any]]:
        return [i for i in self._client().get(f"{API}/v2/inbox").json()["items"] if i["kind"] == "specialist_rejection"]


class TestUnitReview(_Home):
    def test_served_review_is_the_gate_decision_with_labels_tones_and_pins(self):
        cards = lg._round(POLICY)
        lg._finish(cards["sdk"], "reject", "sdk", findings=["removed <b>Client.close</b>"])
        review = self._unit()["specialist_review"]
        gate = lg._review({"pr_number": 21})
        self.assertEqual({k: review[k] for k in ("state", "reason", "policy_revision", "countersignable",
                                                 "failing_reviewer_ids", "countersign_id")},
                         {k: gate[k] for k in ("state", "reason", "policy_revision", "countersignable",
                                               "failing_reviewer_ids", "countersign_id")})
        self.assertEqual((review["label"], review["tone"], review["head_sha"], review["base_branch"]),
                         ("Blocked", "bad", SHA, "main"))
        self.assertEqual((review["round"]["id"], review["round"]["index"]), (gate["round"]["id"], 1))
        rows = {r["id"]: r for r in review["reviewers"]}
        self.assertEqual((rows["sdk"]["label"], rows["sdk"]["tone"], rows["sdk"]["verdict"], rows["sdk"]["findings"]),
                         ("Rejected", "bad", "reject", ["removed <b>Client.close</b>"]))  # markup served as text
        self.assertEqual((rows["maint"]["label"], rows["maint"]["action"]), ("Running", None))
        self.assertEqual(rows["sdk"]["action"], "Address its findings and re-verify")
        [act] = review["actions"]
        self.assertEqual((act["kind"], act["endpoint"], act["enabled"]), ("countersign_specialists", "/countersign", True))
        self.assertEqual(act["pins"], {"repo": "acme-sample", "change_id": 21, "expected_head_sha": SHA,
                                       "specialist_reviewer_ids": ["sdk"], "policy_revision": lg._revision(POLICY),
                                       "base_branch": "main"})
        self.assertEqual([i["name"] for i in act["inputs"]], ["why"])

    def test_pending_and_unfinished_reviews_serve_no_countersign_and_no_inbox_item(self):
        lg._round(POLICY)  # both reviewers still running
        review = self._unit()["specialist_review"]
        self.assertEqual((review["state"], review["countersignable"], review["actions"]), ("blocked", False, []))
        self.assertEqual({r["state"] for r in review["reviewers"]}, {"pending"})
        self.assertEqual(self._inbox(), [])

    def test_a_failing_set_with_a_required_reviewer_still_running_is_not_countersignable(self):
        from tests._repo_fixtures import _set_repo_field

        policy = [*POLICY, {**POLICY[0], "id": "api", "name": "API surface"}]
        _set_repo_field("acme-sample", specialist_reviewers=policy)
        cards = lg._round(policy)
        lg._finish(cards["sdk"], "reject", "sdk")
        review = self._unit()["specialist_review"]
        self.assertEqual((review["failing_reviewer_ids"], review["countersignable"], review["actions"]),
                         (["sdk"], False, []))
        self.assertEqual(self._inbox(), [])

    def test_advisory_reject_alone_is_shown_and_never_gates(self):
        cards = lg._round(POLICY)
        lg._finish(cards["sdk"], "pass", "sdk")
        lg._finish(cards["maint"], "reject", "maint", findings=["duplicated parser"])
        review = self._unit()["specialist_review"]
        self.assertEqual((review["state"], review["label"], review["actions"]), ("pass", "Passed", []))
        self.assertEqual(review["reviewers"][1]["findings"], ["duplicated parser"])
        self.assertEqual(self._inbox(), [])

    def test_no_policy_and_no_roster_reads_nothing_and_serves_null(self):
        from factonio.repos import specialist_gate
        from tests._repo_fixtures import _set_repo_field

        _set_repo_field("acme-sample", specialist_reviewers=[])
        with mock.patch.object(specialist_gate, "_trail_rows", wraps=specialist_gate._trail_rows) as rows:
            unit = self._unit()
        self.assertIsNone(unit["specialist_review"])
        rows.assert_not_called()

    def test_a_roster_without_a_current_policy_stays_visible_and_blocks_as_stale(self):
        from tests._repo_fixtures import _set_repo_field

        cards = lg._round(POLICY)
        lg._finish(cards["sdk"], "pass", "sdk")
        _set_repo_field("acme-sample", specialist_reviewers=[])  # the last required reviewer removed
        review = self._unit()["specialist_review"]
        self.assertEqual((review["state"], review["policy_revision"], review["reviewers"]), ("blocked", None, []))
        self.assertIn("required policy revision changed", review["reason"])
        self.assertEqual([r["state"] for r in review["history"][0]["reviewers"]], ["pass", "pending"])

    def test_status_cli_withholds_home_paths_like_the_api_and_keeps_safe_text_and_identities(self):
        from tests._repo_fixtures import _cli

        home = os.environ["HERMES_HOME"]
        leak, safe = f"see {home}/plugin-data/factonio/repos.json for details", "removed Client.close"
        cards = lg._round(POLICY)
        lg._finish(cards["sdk"], "reject", "sdk", findings=[leak, safe], reason=f"read {home}/notes")
        lg._finish(cards["maint"], "pass", "maint", findings=[safe])
        argv = ("specialists", "status", lg.REPO, "--change", "21", "--base-branch", "main")
        texts = [_cli()(*argv, "--head-sha", head, "--json")[1] for head in (SHA, OTHER)]
        texts.append(_cli()(*argv, "--head-sha", SHA)[1])
        self.assertFalse([t for t in texts if home in t])
        current, moved = (json.loads(t)["specialist_review"] for t in texts[:2])
        api = self._unit()["specialist_review"]
        keys = ("id", "state", "verdict", "reason", "findings", "card_id", "head_sha", "brief_sha256")
        for cli in (current["reviewers"], moved["history"][0]["reviewers"]):
            self.assertEqual([{k: r[k] for k in keys} for r in cli], [{k: r[k] for k in keys} for r in api["reviewers"]])
        self.assertEqual([r["findings"] for r in current["reviewers"]], [["[redacted]", safe], [safe]])
        self.assertEqual((current["reviewers"][0]["reason"], current["policy_revision"]),
                         ("[redacted]", lg._revision(POLICY)))

    def test_late_advisory_result_stays_under_the_round_and_head_it_reviewed(self):
        older = lg._round(POLICY)
        lg._finish(older["sdk"], "pass", "sdk")
        _snapshot(head=OTHER)
        fx._fixtures()[1]._insert_cards(self.home / "kanban.db", WS, [{**_build(head=OTHER), "id": "t_b2",
                                                                         "offset": 3}])
        lg._round(POLICY, head=OTHER)
        lg._finish(older["maint"], "reject", "maint", findings=["late duplication note"])
        review = self._unit()["specialist_review"]
        self.assertEqual((review["head_sha"], review["round"]["index"]), (OTHER, 2))
        self.assertEqual({r["state"] for r in review["reviewers"]}, {"pending"})
        [earlier] = review["history"]
        self.assertEqual((earlier["index"], earlier["head_sha"]), (1, SHA))
        self.assertEqual({r["id"]: r["findings"] for r in earlier["reviewers"]},
                         {"sdk": [], "maint": ["late duplication note"]})

    def test_reviews_read_the_lent_snapshots_once_per_repository_and_workstream(self):
        from factonio.repos import specialist_gate as sg

        cards = lg._round(POLICY)
        lg._finish(cards["sdk"], "reject", "sdk")
        _snapshot(pr=22)
        fx._fixtures()[1]._insert_cards(self.home / "kanban.db", WS, [_build(pr=22)])
        lg._round(POLICY, pr=22)
        refuse = mock.Mock(side_effect=AssertionError("the reader opened its own connection"))
        with mock.patch.object(sg, "_trail_rows", wraps=sg._trail_rows) as rows, \
                mock.patch.object(sg, "_card_rows", wraps=sg._card_rows) as card_rows, \
                mock.patch.object(sg, "query_trail_ro", refuse), mock.patch.object(sg, "open_kanban_ro", refuse):
            units = self._client().get(f"{API}/v2/workstreams/{WS}").json()["units"]
        self.assertEqual((rows.call_count, card_rows.call_count), (1, 1))
        self.assertEqual(sorted(u["specialist_review"]["round"]["pr_number"] for u in units), [21, 22])

    def test_a_poll_parses_each_round_once_however_many_units_share_the_repository(self):
        # spec.md Scale: rounds and Card owners are indexed once per batched read, never rescanned per Unit or target.
        from factonio.repos import specialist_gate as sg

        units, rounds = 4, 4
        fx._fixtures()[1]._insert_cards(self.home / "kanban.db", WS, [_build(pr=pr) for pr in range(22, 21 + units)])
        for pr in range(21, 21 + units):
            _snapshot(pr=pr)
            for _ in range(rounds - 1):
                lg._round(POLICY, pr=pr, ids={})
            lg._finish(lg._round(POLICY, pr=pr)["sdk"], "reject", "sdk")
        memo.clear()
        client = fx._client()[1]
        served = []
        for read in ("cold", "warm"):
            with mock.patch.object(sg, "parse_roster", wraps=sg.parse_roster) as parse, \
                    mock.patch.object(sp, "specialist_reviews", wraps=sp.specialist_reviews) as batches:
                res = client.get(f"{API}/v2/workstreams/{WS}")
            self.assertEqual(res.status_code, 200, res.text)
            self.assertLessEqual(parse.call_count, batches.call_count * units * rounds, read)
            served.append({u["key"]: u["specialist_review"] for u in res.json()["units"]})
        self.assertEqual(served[0], served[1])
        self.assertEqual(sorted((r["round"]["pr_number"], r["round"]["index"], r["failing_reviewer_ids"])
                                for r in served[0].values()), [(pr, rounds, ["sdk"]) for pr in range(21, 21 + units)])

    def test_unreadable_store_or_invalid_policy_fails_closed(self):
        from factonio.repos import specialist_gate
        from tests._repo_fixtures import _set_repo_field

        lg._round(POLICY)
        with mock.patch.object(specialist_gate, "load_runs_by_task", side_effect=OSError("disk")):
            review = self._unit()["specialist_review"]
        self.assertEqual((review["state"], review["actions"]), ("blocked", []))
        self.assertIn("kanban.db could not be read", review["reason"])
        with mock.patch.object(specialist_gate, "_query_rows", side_effect=sqlite3.DatabaseError("malformed")), \
                mock.patch.object(specialist_gate, "_card_rows") as card_rows:
            review = self._unit()["specialist_review"]
        self.assertEqual((review["state"], review["actions"], card_rows.call_count), ("blocked", [], 0))
        self.assertIn("trail.db could not be read", review["reason"])
        _set_repo_field("acme-sample", specialist_reviewers=[{"id": "BAD"}])
        review = self._unit()["specialist_review"]
        self.assertEqual((review["state"], review["label"]), ("blocked", "Blocked"))
        self.assertIn("policy is invalid", review["reason"])

    def test_countersigned_review_serves_only_the_revoke_pinned_to_its_record(self):
        from factonio.repos import countersign as cs
        from tests.test_countersign import _FakeForge

        cards = lg._round(POLICY)
        lg._finish(cards["sdk"], "inconclusive", "sdk", reason="no SDK baseline is checked in")
        act = self._unit()["specialist_review"]["actions"][0]
        with mock.patch.object(cs, "repo_forge", _FakeForge()):
            row = cs.countersign_specialists(lg.REPO, act["pins"]["change_id"], expected_head_sha=SHA,
                                             specialist_reviewer_ids=act["pins"]["specialist_reviewer_ids"],
                                             policy_revision=act["pins"]["policy_revision"], why="accepted",
                                             actor="cli")["countersign"]
        review = self._unit()["specialist_review"]
        self.assertEqual((review["state"], review["label"], review["countersign_id"]),
                         ("countersigned", "Countersigned", row["id"]))
        self.assertEqual([(a["kind"], a["pins"]) for a in review["actions"]],
                         [("revoke_countersign", {"repo": "acme-sample", "change_id": 21, "revoke": row["id"]})])
        self.assertEqual(self._inbox(), [])

    def test_only_an_open_change_serves_the_countersign_its_post_accepts(self):
        from factonio.repos import countersign as cs
        from tests.test_countersign import _FakeForge

        cards = lg._round(POLICY)
        lg._finish(cards["sdk"], "reject", "sdk")
        [act] = self._unit()["specialist_review"]["actions"]
        self.assertEqual((act["kind"], act["enabled"]), ("countersign_specialists", True))
        body = {**act["pins"], "why": "accepted", "confirmed": True}
        with mock.patch.object(cs, "repo_forge", _FakeForge(state="open", head=SHA)):
            posted = self._client().post(f"{API}/countersign", json=body)
        self.assertEqual(posted.status_code, 201, posted.text)
        cs.revoke_countersign(lg.REPO, 21, posted.json()["countersign"]["id"], why="reconsidered", actor="cli")
        _snapshot(state="CLOSED")  # the same head and base, now closed on the forge
        unit = self._unit()
        review = unit["specialist_review"]
        self.assertEqual((unit["change"]["state"], review["state"], review["countersignable"], review["actions"]),
                         ("closed", "blocked", True, []))  # served read-only, like a merged Change
        self.assertEqual((review["head_sha"], review["base_branch"], review["failing_reviewer_ids"]),
                         (SHA, "main", ["sdk"]))
        self.assertEqual(self._inbox(), [])
        with mock.patch.object(cs, "repo_forge", _FakeForge(state="closed", head=SHA)):
            refused = self._client().post(f"{API}/countersign", json=body)
        self.assertEqual(refused.status_code, 409, refused.text)  # the guard the served view now mirrors


class TestWarmCache(_Home):
    """A warm `GET /v2/workstreams/{ws}` serves what a fresh read and the gate decide when only another Workstream's
    round, rostered Card or countersign of the same Change moved, and keeps the cached view for an unrelated
    target."""

    OTHER_WS = "t-sp-other"

    def _reads(self) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        """``(warm review, fresh review, gate review)`` of Change #21; the warm read never clears the memo."""
        warm = fx._grain_read()[1][WS]["units"][0]["specialist_review"]
        memo.clear()
        fresh = fx._grain_read()[1][WS]["units"][0]["specialist_review"]
        return warm, fresh, lg._review({"pr_number": 21})

    def _agree(self, state: str) -> dict[str, Any]:
        warm, fresh, gate = self._reads()
        self.assertEqual(warm, fresh)
        self.assertEqual((warm["state"], warm["round"]["id"]), (gate["state"], gate["round"]["id"]))
        self.assertEqual(warm["state"], state)
        return warm

    def test_another_workstreams_round_card_and_countersign_of_the_change_re_key_the_view(self):
        from factonio.repos import countersign as cs
        from tests.test_countersign import _FakeForge

        lg._finish(lg._round(POLICY)["sdk"], "pass", "sdk")
        memo.clear()
        self.assertEqual(fx._grain_read()[1][WS]["units"][0]["specialist_review"]["state"], "pass")  # warm it
        cards = lg._round(POLICY, workstream=self.OTHER_WS)  # newer round of #21, rostered elsewhere
        self._agree("blocked")
        lg._finish(cards["sdk"], "inconclusive", "sdk")  # a rostered Card of another Workstream completes
        act = self._agree("blocked")["actions"][0]
        with mock.patch.object(cs, "repo_forge", _FakeForge()):
            signed = cs.countersign_specialists(lg.REPO, 21, expected_head_sha=SHA, why="accepted", actor="cli",
                                                specialist_reviewer_ids=act["pins"]["specialist_reviewer_ids"],
                                                policy_revision=act["pins"]["policy_revision"])["countersign"]
        self.assertEqual(self._agree("countersigned")["countersign_id"], signed["id"])
        cs.revoke_countersign(lg.REPO, 21, signed["id"], why="reconsidered", actor="cli")
        [item] = [i for i in fx._client()[1].get(f"{API}/v2/inbox").json()["items"]  # warm: no memo.clear()
                  if i["kind"] == "specialist_rejection"]
        self.assertEqual(item["actions"], self._agree("blocked")["actions"])

    def test_an_unrelated_target_or_repository_keeps_the_view_cached(self):
        lg._finish(lg._round(POLICY)["sdk"], "pass", "sdk")
        memo.clear()
        projected, views = fx._grain_read()
        self.assertIn(WS, projected)
        lg._finish(lg._round(POLICY, pr=22, workstream=self.OTHER_WS)["sdk"], "reject", "sdk")  # another Change
        lg._round(POLICY, repo="other/repository", slug="other-repository", workstream=self.OTHER_WS)
        projected, warm = fx._grain_read()
        self.assertNotIn(WS, projected)
        self.assertEqual(warm[WS], views[WS])
        _, fresh, gate = self._reads()
        self.assertEqual((fresh, gate["state"]), (views[WS]["units"][0]["specialist_review"], "pass"))

    def test_without_a_policy_or_roster_a_warm_read_checks_no_specialist_evidence(self):
        from factonio.repos import specialist_gate as sg
        from tests._repo_fixtures import _set_repo_field

        _set_repo_field("acme-sample", specialist_reviewers=[])
        memo.clear()
        fx._grain_read()
        lg._round(POLICY, pr=22, workstream=self.OTHER_WS)
        with mock.patch.object(sg, "_card_rows", wraps=sg._card_rows) as cards, \
                mock.patch.object(sg, "_query_rows", wraps=sg._query_rows) as rows:
            projected, views = fx._grain_read()
        self.assertEqual((WS in projected, cards.call_count, rows.call_count), (False, 0, 0))
        self.assertIsNone(views[WS]["units"][0]["specialist_review"])


class TestTargetIdentity(_Home):
    """A Unit's review is decided at one consistent ``(head, base)`` pair, the one its fresh ``ok`` Merge Gate
    snapshot records (the pair the landing gate reads live), warm, cold and after a restart; a snapshot stale for the
    current head never lends its base, so the review fails closed until a fresh snapshot pins both."""

    def _agree(self, state: str, head: str, base: Any) -> dict[str, Any]:
        from tests import test_projection_store as ps

        warm = fx._grain_read()[1][WS]["units"][0]["specialist_review"]  # never clears the memo
        memo.clear()
        cold = fx._grain_read()[1][WS]["units"][0]["specialist_review"]
        ps._restart()
        restarted = fx._grain_read()[1][WS]["units"][0]["specialist_review"]
        gate = lg._review({"pr_number": 21}, head=head, base=base)
        self.assertEqual(warm, cold)
        self.assertEqual(warm, restarted)
        self.assertEqual((warm["state"], warm["reason"], warm["head_sha"], warm["base_branch"]),
                         (gate["state"], gate["reason"], head, base))
        self.assertEqual(warm["state"], state)
        return warm

    def test_a_base_only_retarget_re_decides_at_the_new_base(self):
        lg._finish(lg._round(POLICY)["sdk"], "pass", "sdk")
        memo.clear()
        self._agree("pass", SHA, "main")  # healthy control
        _snapshot(base="release")  # same head, retargeted
        review = self._agree("blocked", SHA, "release")
        self.assertIn("is not the target base release", review["reason"])
        _snapshot(base="main")  # retargeted back
        self._agree("pass", SHA, "main")

    def test_a_snapshot_stale_for_a_new_head_never_lends_its_base(self):
        fx._fixtures()[1]._insert_cards(self.home / "kanban.db", WS, [{**_build(head=OTHER), "id": "t_b21r",
                                                                       "offset": 2}])
        lg._finish(lg._round(POLICY, head=OTHER)["sdk"], "pass", "sdk", head=OTHER)  # round of the new head on main
        memo.clear()
        review = self._agree("blocked", OTHER, None)  # snapshot still at SHA / main: the base is unknown
        self.assertIn("is not the target base unknown", review["reason"])
        self.assertEqual(review["actions"], [])
        _snapshot(head=OTHER, base="release")  # the live Change moved to release with the new head
        self._agree("blocked", OTHER, "release")
        _snapshot(head=OTHER, base="main")  # healthy control: a fresh snapshot pins both
        self._agree("pass", OTHER, "main")


class TestCrossWorkstreamRoster(_Home):
    """A Unit whose Change another Workstream verified (its roster, rounds and Cards live there) serves the gate's
    review before and after the last required reviewer is removed, cold and warm, including a linked local-first
    round; an unrelated target stays undecided and policy-free reads read no specialist evidence."""

    OTHER_WS = "t-sp-review"

    def _parity(self, review: dict[str, Any], state: str) -> None:
        gate = lg._review({"pr_number": 21})
        self.assertEqual((review["state"], review["reason"], review["round"]["id"]),
                         (gate["state"], gate["reason"], gate["round"]["id"]))
        self.assertEqual(review["state"], state)
        self.assertEqual([[(r["id"], r["state"]) for r in h["reviewers"]] for h in review["history"]],
                         [[(r["id"], r["state"]) for r in h["reviewers"]] for h in gate["history"]])

    def _remove_policy(self) -> None:
        from tests._repo_fixtures import _set_repo_field

        _set_repo_field("acme-sample", specialist_reviewers=[])

    def test_removing_the_last_required_reviewer_keeps_the_stale_review_and_history_cold(self):
        _snapshot(pr=22)
        fx._fixtures()[1]._insert_cards(self.home / "kanban.db", WS, [_build(pr=22)])  # unrelated control
        lg._finish(lg._round(POLICY, workstream=self.OTHER_WS)["sdk"], "pass", "sdk")
        self._parity(self._unit_of(21), "pass")
        self._remove_policy()
        review = self._unit_of(21)
        self._parity(review, "blocked")
        self.assertIn("required policy revision changed", review["reason"])
        self.assertEqual((review["round"]["workstream"], [r["state"] for r in review["history"][0]["reviewers"]]),
                         (self.OTHER_WS, ["pass", "pending"]))
        self.assertIsNone(self._unit_of(22))

    def test_a_linked_local_first_round_of_another_workstream_counts(self):
        from factonio import trail

        lg._finish(lg._round(POLICY, pr=None, branch="feat/a", workstream=self.OTHER_WS)["sdk"], "pass", "sdk")
        trail.log_decision("publish_change", repo_slug="acme-sample", phase="publish", why="link", result="published",
                           evidence={"branch": "feat/a", "change_id": 21, "head_sha": SHA, "base_branch": "main"})
        self._remove_policy()
        review = self._unit_of(21)
        self._parity(review, "blocked")
        self.assertEqual(review["round"]["branch"], "feat/a")

    def test_a_warm_view_re_keys_when_another_workstream_rosters_its_change(self):
        from factonio.projections import specialists
        from factonio.repos import specialist_gate as sg

        self._remove_policy()
        memo.clear()
        self.assertIsNone(fx._grain_read()[1][WS]["units"][0]["specialist_review"])
        lg._round(POLICY, pr=22, workstream=self.OTHER_WS)  # another Change: the view stays cached
        projected, _ = fx._grain_read()
        self.assertNotIn(WS, projected)
        lg._finish(lg._round(POLICY, workstream=self.OTHER_WS)["sdk"], "pass", "sdk")
        with mock.patch.object(specialists, "roster_index", wraps=sg.roster_index) as index:
            projected, views = fx._grain_read()
            fx._grain_read()  # same trail.db state: the kept index reads nothing
        self.assertIn(WS, projected)
        self.assertEqual(index.call_count, 1)
        self.assertGreater(index.call_args.kwargs["after"], 0)  # only the rows appended since the kept index
        self._parity(views[WS]["units"][0]["specialist_review"], "blocked")

    def test_a_view_persisted_without_rosters_is_re_projected_after_a_restart_once_one_appears(self):
        from tests import test_projection_store as ps

        self._remove_policy()
        memo.clear()
        self.assertIsNone(fx._grain_read()[1][WS]["units"][0]["specialist_review"])  # inert: persisted
        lg._finish(lg._round(POLICY, workstream=self.OTHER_WS)["sdk"], "pass", "sdk")
        ps._restart()
        projected, views = fx._grain_read()
        self.assertIn(WS, projected)
        self._parity(views[WS]["units"][0]["specialist_review"], "blocked")

    def _unit_of(self, pr: int) -> Any:
        units = self._client().get(f"{API}/v2/workstreams/{WS}").json()["units"]
        [unit] = [u for u in units if u["key"] == f"pr:{lg.REPO}#{pr}"]
        return unit["specialist_review"]

    def test_index_covers_exactly_the_rostered_and_linked_targets_of_a_repository(self):
        from factonio.repos.specialist_gate import RosterIndex, index_rosters

        keys = ("acme-sample", "acme/sample", "acme/sample")
        index = index_rosters([
            ("acme/sample", "spawn_verify", "spawned", {"pr_number": 21, "specialists": "malformed"}),
            ("acme-sample", "spawn_verify", "spawned", {"pr_number": None, "branch": "feat/a", "specialists": {}}),
            ("acme-sample", "spawn_verify", "spawned", {"pr_number": 30, "specialists": None}),  # policy-free round
            ("acme-sample", "publish_change", "published", {"change_id": 22, "branch": "feat/a"}),
            ("acme-sample", "publish_change", "refused", {"change_id": 23, "branch": "feat/a"}),
            ("acme-sample", "publish_change", "published", {"change_id": 24, "branch": "feat/b"}),
            ("other/repo", "spawn_verify", "spawned", {"pr_number": 25, "specialists": {}})])
        covered = [t for t in ({"pr_number": n} for n in range(20, 27)) if index.covers(keys, t)]
        self.assertEqual(covered, [{"pr_number": 21}, {"pr_number": 22}])
        self.assertEqual([index.covers(keys, {"branch": b}) for b in ("feat/a", "feat/b")], [True, False])
        self.assertFalse(index.covers(("other-repo", "", ""), {"pr_number": 21}))
        self.assertEqual(RosterIndex().merged(index), index)

    def test_kept_index_is_extended_reused_or_rebuilt_when_its_row_changed(self):
        from factonio.projections import specialists
        from factonio.repos import specialist_gate as sg

        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE decisions (repo_slug TEXT, decision TEXT, result TEXT, evidence_json TEXT)")
        rows = [("acme-sample", "spawn_verify", "x", json.dumps({"pr_number": n, "specialists": {}})) for n in (1, 2)]
        conn.executemany("INSERT INTO decisions VALUES (?, ?, ?, ?)", rows)
        anchors = {1: "a1", 2: "a2"}

        def anchor(rowid: int) -> str:
            return anchors[rowid]

        with mock.patch.object(specialists, "roster_index", wraps=sg.roster_index) as read:
            first = specialists.rosters(conn, identity="i", upto=1, anchor=anchor)
            specialists.keep_rosters("i", 1, "a1", first)
            self.assertIs(specialists.rosters(conn, identity="i", upto=1, anchor=anchor), first)
            grown = specialists.rosters(conn, identity="i", upto=2, anchor=anchor)
            anchors[1] = "recreated"
            fresh = specialists.rosters(conn, identity="i", upto=2, anchor=anchor)
        self.assertEqual([c.kwargs["after"] for c in read.call_args_list], [0, 1, 0])
        self.assertEqual({t for _, t in grown.rostered}, {("pr", 1), ("pr", 2)})
        self.assertEqual(fresh, grown)
        self.assertEqual(sg.roster_index(None, upto=9), sg.RosterIndex())
        self.assertEqual(sg.roster_index(sqlite3.connect(":memory:"), upto=9), sg.RosterIndex())


class TestLandedReview(_Home):
    """A merged Unit keeps the specialist review it landed on, read-only: the round, head, base and revision the
    landing recorded with every result of that round as reviewed (a late advisory finding included), never the
    merge SHA, a later policy or round, and never a countersign, revoke or inbox item; warm, cold and after a
    restart."""

    def _verified_round(self) -> dict[str, str]:
        from tests._repo_fixtures import _complete
        from tests.test_merge_method_and_ask_defaults import _verify_card

        code, behavior = _verify_card("code"), _verify_card("behavior")
        _complete(code, "pass")
        _complete(behavior, "pass")
        return lg._round(POLICY, verify_code_task_id=code, verify_behavior_task_id=behavior)

    def _land(self) -> dict[str, Any]:
        from factonio.repos import merge_pr

        with mock.patch("factonio.repos._run_gh", lg.FakeGh()):
            res = merge_pr(lg.REPO, 21, expected_head_sha=SHA)
        self.assertTrue(res["merged"], res)
        return res

    def _review(self) -> dict[str, Any]:
        """The merged Unit's review, equal warm, cold and after a restart."""
        from tests import test_projection_store as ps

        warm = fx._grain_read()[1][WS]["units"][0]["specialist_review"]  # never clears the memo
        memo.clear()
        cold = fx._grain_read()[1][WS]["units"][0]["specialist_review"]
        ps._restart()
        self.assertEqual(warm, cold)
        self.assertEqual(warm, fx._grain_read()[1][WS]["units"][0]["specialist_review"])
        self.assertEqual(self._inbox(), [])
        return warm

    def _read_only(self, review: dict[str, Any], state: str, round_id: str) -> dict[str, dict[str, Any]]:
        self.assertEqual((review["state"], review["head_sha"], review["base_branch"], review["round"]["id"],
                          review["policy_revision"], review["countersignable"], review["actions"]),
                         (state, SHA, "main", round_id, lg._revision(POLICY), False, []))
        self.assertEqual([r["action"] for r in review["reviewers"]], [None, None])
        return {r["id"]: r for r in review["reviewers"]}

    def test_a_late_advisory_rejection_after_landing_stays_visible_under_the_landed_round(self):
        cards = self._verified_round()
        lg._finish(cards["sdk"], "pass", "sdk")
        memo.clear()
        before = fx._grain_read()[1][WS]["units"][0]["specialist_review"]  # warm: the open Change
        self.assertEqual((before["state"], [r["state"] for r in before["reviewers"]]), ("pass", ["pass", "pending"]))
        round_id = self._land()["specialist_review"]["round"]["id"]
        self.assertEqual(self._review()["reviewers"][1]["state"], "pending")
        lg._finish(cards["maint"], "reject", "maint", findings=["late duplication finding"])
        rows = self._read_only(self._review(), "pass", round_id)
        self.assertEqual((rows["maint"]["label"], rows["maint"]["findings"], rows["maint"]["head_sha"]),
                         ("Rejected", ["late duplication finding"], SHA))

    def test_a_later_policy_snapshot_or_round_never_replaces_the_landed_review(self):
        from tests._repo_fixtures import _set_repo_field

        cards = self._verified_round()
        lg._finish(cards["sdk"], "pass", "sdk")
        round_id = self._land()["specialist_review"]["round"]["id"]
        _set_repo_field("acme-sample", specialist_reviewers=[{**POLICY[0], "brief": "Flag renamed methods."}])
        _snapshot(head=OTHER, base="release")
        lg._finish(lg._round(POLICY, head=OTHER, base="release")["sdk"], "reject", "sdk", head=OTHER)
        review = self._review()
        self._read_only(review, "pass", round_id)
        self.assertEqual((review["round"]["index"], review["history"]), (1, []))

    def test_a_later_malformed_or_valid_round_at_the_same_target_never_changes_the_recorded_review(self):
        from factonio import trail

        lg._finish(self._verified_round()["sdk"], "pass", "sdk")
        round_id = self._land()["specialist_review"]["round"]["id"]
        landed = self._review()
        rows = self._read_only(landed, "pass", round_id)
        self.assertEqual((landed["round"]["index"], rows["sdk"]["state"]), (1, "pass"))
        trail.log_decision("spawn_verify", workstream=WS, repo_slug="acme-sample", phase="verify", why="bad",
                           result="spawned", evidence={"pr_number": 21, "head_sha": SHA,
                                                       "specialists": {"schema_version": 1}})
        self.assertEqual(self._review(), landed)
        lg._finish(lg._round(POLICY)["sdk"], "reject", "sdk", findings=["post-landing finding"])
        self.assertEqual(self._review(), landed)

    def test_a_countersigned_landing_serves_no_revoke(self):
        from factonio.repos import countersign as cs
        from tests.test_countersign import _FakeForge

        lg._finish(self._verified_round()["sdk"], "reject", "sdk", findings=["removed Client.close"])
        act = self._unit()["specialist_review"]["actions"][0]
        with mock.patch.object(cs, "repo_forge", _FakeForge()):
            signed = cs.countersign_specialists(lg.REPO, 21, expected_head_sha=SHA, why="intentional", actor="cli",
                                                specialist_reviewer_ids=act["pins"]["specialist_reviewer_ids"],
                                                policy_revision=act["pins"]["policy_revision"])["countersign"]
        self.assertEqual([a["kind"] for a in self._unit()["specialist_review"]["actions"]], ["revoke_countersign"])
        round_id = self._land()["specialist_review"]["round"]["id"]
        review = self._review()
        self.assertEqual((review["countersign_id"], review["failing_reviewer_ids"]), (signed["id"], ["sdk"]))
        rows = self._read_only(review, "countersigned", round_id)
        self.assertEqual(rows["sdk"]["findings"], ["removed Client.close"])

    def test_an_unrecorded_landing_is_not_recorded_and_a_same_head_re_verify_infers_nothing(self):
        from factonio import trail

        cards = lg._round(POLICY)
        lg._finish(cards["sdk"], "pass", "sdk")
        trail.log_decision("land_change", workstream=WS, repo_slug="acme-sample", phase="merge", why="merged",
                           result="merged", evidence={"change_id": 21, "repo": lg.REPO, "head_sha": SHA,
                                                      "landed_sha": "c" * 40})
        expected = {"state": "not_recorded", "label": "Not recorded", "round": None, "head_sha": None,
                    "policy_revision": None, "countersignable": False, "failing_reviewer_ids": [],
                    "countersign_id": None, "reviewers": [], "history": [], "actions": []}
        before = self._review()
        self.assertEqual({k: before[k] for k in expected}, expected)
        lg._finish(cards["maint"], "reject", "maint", findings=["late duplication finding"])
        lg._finish(lg._round(POLICY)["sdk"], "reject", "sdk", findings=["post-landing finding"])  # re-verify at SHA
        self.assertEqual(self._review(), before)

    def test_an_unreadable_landing_record_fails_closed_without_actions(self):
        from factonio.repos import specialist_gate

        lg._finish(self._verified_round()["sdk"], "pass", "sdk")
        self._land()
        memo.clear()
        with mock.patch.object(specialist_gate, "_landing_rows", side_effect=sqlite3.DatabaseError("malformed")):
            review = self._unit()["specialist_review"]
        self.assertEqual((review["state"], review["actions"], review["round"]), ("blocked", [], None))
        self.assertIn("trail.db could not be read", review["reason"])

    def test_a_missing_or_malformed_recorded_round_is_unreadable_and_borrows_no_other_round(self):
        from factonio import trail

        lg._finish(self._verified_round()["sdk"], "pass", "sdk")
        self._land()
        lg._finish(lg._round(POLICY, head=OTHER)["sdk"], "reject", "sdk", head=OTHER, findings=["post-landing finding"])
        bad = trail.log_decision("spawn_verify", workstream=WS, repo_slug="acme-sample", phase="verify", why="bad",
                                 result="spawned", evidence={"pr_number": 21, "head_sha": SHA,
                                                             "specialists": {"schema_version": 1}})
        for round_id in ("d_gone", bad["id"]):  # never recorded / superseded, then a malformed roster
            trail.log_decision("land_change", workstream=WS, repo_slug="acme-sample", phase="merge", why="merged",
                               result="merged", evidence={"change_id": 21, "repo": lg.REPO, "head_sha": SHA,
                                                          "specialist_review": {"state": "pass", "round_id": round_id,
                                                                                "policy_revision": lg._revision(POLICY)}})
            review = self._review()
            self.assertEqual((review["state"], review["round"], review["head_sha"], review["reviewers"],
                              review["history"], review["actions"]), ("blocked", None, None, [], [], []), round_id)
            self.assertIn("recorded specialist round", review["reason"])
            self.assertNotIn("post-landing finding", json.dumps(review))

    def test_a_later_round_rostering_the_landed_cards_never_changes_their_landed_results(self):
        cards = self._verified_round()
        lg._finish(cards["sdk"], "pass", "sdk")
        round_id = self._land()["specialist_review"]["round"]["id"]
        landed = self._review()
        self.assertEqual([r["state"] for r in landed["reviewers"]], ["pass", "pending"])
        lg._round(POLICY, head=OTHER, ids=cards)  # a later round naming the same Cards
        review = self._review()
        self._read_only(review, "pass", round_id)
        self.assertEqual(review, landed)

    def test_an_unrecorded_landing_stays_not_recorded_when_a_later_rounds_card_is_unreadable(self):
        from factonio import trail
        from factonio.repos import specialist_gate

        trail.log_decision("land_change", workstream=WS, repo_slug="acme-sample", phase="merge", why="merged",
                           result="merged", evidence={"change_id": 21, "repo": lg.REPO, "head_sha": SHA})
        lg._round(POLICY)  # a round after landing names Cards
        memo.clear()
        with mock.patch.object(specialist_gate, "_card_rows", side_effect=sqlite3.DatabaseError("malformed")):
            review = fx._grain_read()[1][WS]["units"][0]["specialist_review"]
        self.assertEqual((review["state"], review["round"], review["history"]), ("not_recorded", None, []))

    def test_a_change_merged_on_the_forge_without_a_landing_serves_not_recorded_with_no_actions(self):
        from tests.test_mechanical_verify_dashboard import _gate_result
        from factonio.repos.pr_gate import capture_change_gate_snapshot

        lg._finish(lg._round(POLICY)["sdk"], "reject", "sdk", findings=["removed Client.close"])
        open_ = self._unit()
        self.assertEqual((open_["change"]["state"], open_["specialist_review"]["state"]), ("open", "blocked"))
        self.assertEqual([a["kind"] for a in open_["specialist_review"]["actions"]], ["countersign_specialists"])
        capture_change_gate_snapshot(lg.REPO, 21, _gate_result(head_sha=SHA, state="MERGED", repo=lg.REPO),
                                     source="change_gate")  # merged outside Factonio: no land_change recorded
        unit = self._unit()
        review = unit["specialist_review"]
        self.assertEqual((unit["change"]["state"], unit["merge_state"]), ("merged", "merged"))
        self.assertEqual((review["state"], review["round"], review["head_sha"], review["reviewers"],
                          review["countersignable"], review["actions"]), ("not_recorded", None, None, [], False, []))
        self.assertEqual(self._inbox(), [])

    def test_a_merged_unit_without_policy_or_roster_reads_nothing_and_serves_null(self):
        from factonio import trail
        from factonio.repos import specialist_gate
        from tests._repo_fixtures import _set_repo_field

        _set_repo_field("acme-sample", specialist_reviewers=[])
        trail.log_decision("land_change", workstream=WS, repo_slug="acme-sample", phase="merge", why="merged",
                           result="merged", evidence={"change_id": 21, "repo": lg.REPO, "head_sha": SHA})
        with mock.patch.object(specialist_gate, "_trail_rows", wraps=specialist_gate._trail_rows) as rows:
            self.assertIsNone(self._review())
        rows.assert_not_called()


class TestInbox(_Home):
    def test_required_reject_on_an_open_change_is_a_needs_you_item_with_the_same_action(self):
        cards = lg._round(POLICY)
        lg._finish(cards["sdk"], "reject", "sdk")
        client = self._client()
        [item] = [i for i in client.get(f"{API}/v2/inbox").json()["items"] if i["kind"] == "specialist_rejection"]
        unit = client.get(f"{API}/v2/workstreams/{WS}").json()
        self.assertEqual((item["lane"], item["needs_you"], item["unit_key"]), ("needs_you", True, "pr:acme/sample#21"))
        self.assertEqual(item["actions"], unit["units"][0]["specialist_review"]["actions"])
        self.assertEqual(unit["units"][0]["need"], {"item_id": item["id"], "kind": "specialist_rejection"})
        self.assertEqual(unit["needs_you_count"], 1)
        self.assertEqual(client.get(f"{API}/status").json()["attention"]["need_you_count"], 1)
        self.assertIn("countersign", item["sentence"])

    def test_a_running_build_retry_keeps_the_item_handled_and_disables_the_countersign(self):
        cards = lg._round(POLICY)
        lg._finish(cards["sdk"], "reject", "sdk")
        fx._fixtures()[1]._insert_cards(self.home / "kanban.db", WS, [{**_build(), "id": "t_retry",
                                                                         "status": "running", "offset": 9}])
        [item] = self._inbox()
        self.assertEqual((item["lane"], item["actions"][0]["enabled"]), ("handled", False))


class TestPureViews(unittest.TestCase):
    def test_unknown_states_fail_closed_and_action_needs_a_full_head_and_slug(self):
        review = {"state": "mystery", "reason": "x", "reviewers": [{"id": "a", "state": "weird", "role": "required"}],
                  "round": None, "history": [], "countersignable": True, "failing_reviewer_ids": ["a"],
                  "policy_revision": "e" * 64, "countersign_id": None}
        view = sp.review_view({"review": review, "live_head": SHA, "change_id": 7, "target_base": "main"}, slug="s")
        self.assertEqual((view["label"], view["tone"], view["reviewers"][0]["label"], view["actions"]),
                         ("Blocked", "bad", "Unreadable", []))
        blocked = {**review, "state": "blocked"}
        for head, slug in ((None, "s"), ("abc", "s"), (SHA, None)):
            self.assertEqual(sp.review_actions(blocked, {"live_head": head, "change_id": 7}, slug=slug), [])
        self.assertIsNone(sp.review_view(None, slug="s"))

    def test_served_text_withholds_host_paths_as_the_redaction_marker(self):
        row = {"id": "a", "name": "A", "role": "required", "state": "reject", "findings": ["see /home/alice/x"],
               "reason": "fine"}
        self.assertEqual(sp._reviewer(row, ())["findings"], ["[redacted]"])

    def test_lifecycle_resolves_forge_merges_and_never_merges_a_unit_without_a_change(self):
        from types import SimpleNamespace

        from factonio.projections.workstream_units import lifecycle_unit

        unit = {"key": "pr:acme/api#7", "kind": "pr", "number": 7, "repo": "acme/api", "merged": False,
                "cards": [fx._card("t_b", "build", "done", fx.T0, pr=fx._pr())]}
        facts: Any = SimpleNamespace(meta={"change_gates": [{**fx._gate(), "state": "merged"}]})
        open_: Any = SimpleNamespace(meta={"change_gates": [fx._gate()]})
        self.assertTrue(lifecycle_unit(unit, facts)["merged"])
        self.assertFalse(lifecycle_unit(unit, open_)["merged"])
        for orphan in ({**unit, "number": None, "merged": True}, {**unit, "kind": "local", "key": "local: ",
                                                                   "merged": True}):
            self.assertFalse(lifecycle_unit(orphan, facts)["merged"], orphan)
        local = {**unit, "kind": "local", "key": "local:feat/x", "number": None, "merged": True}
        self.assertTrue(lifecycle_unit(local, facts)["merged"])

    def test_reviewer_card_id_is_served_only_when_it_is_a_valid_card_id(self):
        row = {"id": "a", "name": "A", "role": "required", "state": "pass"}
        for stored, served in (("t_ab12cd34", "t_ab12cd34"), ("/home/alice/.hermes/kanban.db", None),
                               ("t_1 ", None), ("", None), (7, None)):
            self.assertEqual(sp._reviewer({**row, "card_id": stored}, ())["card_id"], served, stored)

    def test_unit_request_binds_the_snapshot_head_and_base_or_fails_closed(self):
        unit = {"key": "pr:acme/api#7", "kind": "pr", "number": 7, "repo": "acme/api", "merged": False,
                "cards": [fx._card("t_b", "build", "done", fx.T0, pr=fx._pr())]}
        req = sp.unit_request(unit, [{**fx._gate(), "base_branch": "main"}])
        self.assertEqual((req["target"], req["live_head"], req["target_base"]), ({"pr_number": 7}, SHA, "main"))
        for gates in ([], [fx._gate(OTHER)], [{**fx._gate(), "ok": False, "base_branch": "main"}],
                      [{**fx._gate(), "base_branch": " "}], [fx._gate()]):  # none, stale, failed, blank, baseless
            req = sp.unit_request(unit, gates)
            self.assertEqual((req["live_head"], req["target_base"]), (SHA, None), gates)
        self.assertEqual(req["lifecycle"], "open")
        closed = sp.unit_request(unit, [{**fx._gate(), "base_branch": "main", "state": "closed"}]) or {}
        self.assertEqual((closed["live_head"], closed["target_base"], closed["lifecycle"]), (SHA, "main", "closed"))
        self.assertEqual(sp.review_view({**closed, "review": {"state": "blocked", "reviewers": [], "history": [],
                                                              "round": None, "countersignable": True,
                                                              "failing_reviewer_ids": ["a"],
                                                              "policy_revision": "e" * 64}}, slug="s")["actions"], [])
        stale = {**fx._gate(OTHER), "base_branch": "release", "checked_at": "2027-02-01T00:00:00+00:00"}
        self.assertIsNone(sp.unit_request(unit, [{**fx._gate(), "base_branch": "main"}, stale])["target_base"])
        self.assertEqual(sp.unit_request({**unit, "merged": True}, [{**fx._gate(), "base_branch": "main"}]),
                         {"repo": "acme/api", "target": {"pr_number": 7}, "change_id": 7, "live_head": None,
                          "target_base": None, "landed": True})  # pinned to the landed review, never a snapshot
        local = {"key": "local:feat/x", "kind": "local", "number": None, "repo": "", "merged": False, "cards": [
            fx._card("t_l", "build", "done", fx.T0, local_target={"repo": "acme/api", "branch": "feat/x",
                                                                  "head_sha": SHA, "base_branch": "dev"})]}
        req = sp.unit_request(local, [])
        self.assertEqual((req["target"], req["live_head"], req["target_base"]), ({"branch": "feat/x"}, SHA, "dev"))
        req = sp.unit_request({**local, "merged": True}, [])
        self.assertEqual((req["target"], req["live_head"], req["landed"]), ({"branch": "feat/x"}, None, True))
        other = fx._card("t_o", "build", "done", fx.T0 + 60, local_target={"repo": "acme/other", "branch": "feat/x",
                                                                       "head_sha": OTHER, "base_branch": "release"})
        req = sp.unit_request({**local, "cards": [*local["cards"], other]}, []) or {}  # same branch, another Repository
        self.assertEqual((req["repo"], req["live_head"], req["target_base"]), ("acme/api", SHA, "dev"))

    def test_a_late_result_for_an_earlier_head_never_replaces_the_current_local_round(self):
        from factonio.projections.workstream_units import change_view

        def build(cid: str, at: float, head: str) -> dict[str, Any]:
            return fx._card(cid, "build", "done", at, local_target={"repo": "acme/api", "branch": "feat/x",
                                                                    "head_sha": head, "base_branch": "dev"})

        cards = [build("t_h1", fx.T0, SHA), build("t_h2", fx.T0 + 60, OTHER), build("t_h1b", fx.T0 + 120, SHA)]
        local = {"key": "local:feat/x", "kind": "local", "number": None, "repo": "", "merged": False, "cards": cards}
        req = sp.unit_request(local, []) or {}
        self.assertEqual((req["live_head"], req["target_base"]), (OTHER, "dev"))  # H2, the round change_view serves
        self.assertEqual((change_view(local, fx._facts(cards)) or {})["head_sha"], req["live_head"])
        foreign = fx._card("t_o", "build", "done", fx.T0 + 180, local_target={
            "repo": "acme/other", "branch": "feat/x", "head_sha": "c" * 40, "base_branch": "release"})
        short = fx._card("t_s", "build", "done", fx.T0 + 240, local_target={
            "repo": "acme/api", "branch": "feat/x", "head_sha": "abc123", "base_branch": "dev"})
        req = sp.unit_request({**local, "cards": [*cards, foreign, short]}, []) or {}
        self.assertEqual((req["live_head"], req["target_base"]), (OTHER, "dev"))  # other Repository, short SHA skipped

    def test_countersign_action_label_names_the_set_and_the_target(self):
        one = actions.countersign_specialists_action(repo="r", change_id="feat/x", expected_head_sha=SHA,
                                                     specialist_reviewer_ids=["a", "b"], policy_revision="e" * 64)
        self.assertEqual(one["label"], "Countersign 2 specialist reviews")
        self.assertIn("branch feat/x", one["consequence_label"])
        self.assertIn("not publish approval", one["consequence_label"])
        self.assertNotIn("base_branch", one["pins"])


@contextlib.contextmanager
def _worker() -> Iterator[None]:
    with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_worker"}):
        yield


class TestReposAndStatus(_Home):
    def test_list_serves_counts_and_detail_serves_the_full_policy(self):
        client = self._client()
        [item] = client.get(f"{API}/v2/repos").json()["repos"]
        self.assertEqual(item["specialist_policy_summary"], {"required_count": 1, "advisory_count": 1,
                                                             "required_policy_revision": lg._revision(POLICY),
                                                             "valid": True})
        self.assertNotIn("specialist_policy", item)
        policy = client.get(f"{API}/v2/repos/acme-sample").json()["specialist_policy"]
        self.assertEqual((policy["valid"], policy["editable"], policy["edit_disabled_reason"]), (True, True, None))
        self.assertEqual([(r["id"], r["role"], r["brief"], r["model"]["selection"]) for r in policy["reviewers"]],
                         [("sdk", "required", "Flag removed methods.", "inherit"),
                          ("maint", "advisory", "Flag duplication.", "inherit")])
        with _worker():
            policy = self._client().get(f"{API}/v2/repos/acme-sample").json()["specialist_policy"]
        self.assertEqual(policy["editable"], False)
        self.assertIn("owner-only", policy["edit_disabled_reason"])

    def test_invalid_and_empty_policies_are_distinct(self):
        from tests._repo_fixtures import _set_repo_field

        _set_repo_field("acme-sample", specialist_reviewers=[{"id": "BAD"}])
        client = self._client()
        self.assertEqual(client.get(f"{API}/v2/repos").json()["repos"][0]["specialist_policy_summary"],
                         {"required_count": 0, "advisory_count": 0, "required_policy_revision": None, "valid": False})
        policy = client.get(f"{API}/v2/repos/acme-sample").json()["specialist_policy"]
        self.assertEqual((policy["valid"], policy["reviewers"]), (False, []))
        self.assertTrue(policy["error"])
        _set_repo_field("acme-sample", specialist_reviewers=[])
        policy = self._client().get(f"{API}/v2/repos/acme-sample").json()["specialist_policy"]
        self.assertEqual((policy["valid"], policy["reviewers"], policy["required_policy_revision"]), (True, [], None))

    def test_status_advertises_the_capability_on_the_policy_write_route(self):
        from dashboard import plugin_api

        caps = self._client().get(f"{API}/status").json()["capabilities"]
        self.assertIn("specialist_reviewers", caps)
        self.assertEqual(plugin_api._CAPABILITY_ROUTES["specialist_reviewers"], ("PATCH", "/repos/{slug}"))

    def test_gets_write_nothing(self):
        cards = lg._round(POLICY)
        lg._finish(cards["sdk"], "reject", "sdk")
        before = fx.enrichment_snapshot(self.home)
        client = self._client()
        for path in (f"/v2/workstreams/{WS}", "/v2/inbox", "/v2/repos", "/v2/repos/acme-sample", "/status"):
            self.assertEqual(client.get(f"{API}{path}").status_code, 200, path)
        self.assertEqual(fx._changed(before, fx.enrichment_snapshot(self.home)), set())
        self.assertNotIn(str(self.home), json.dumps(client.get(f"{API}/v2/workstreams/{WS}").json()))


class TestRetryHistorySpecialist(_Home):
    """A Build retry's ``retry_summary`` marks each specialist round from its own recorded result: the gate covers a
    recorded round only with that round's own active countersign (`specialist_gate.signed_rounds`), never the next."""

    def _sign(self) -> str:
        from factonio.repos import countersign as cs
        from tests.test_countersign import _FakeForge

        act = self._unit()["specialist_review"]["actions"][0]
        with mock.patch.object(cs, "repo_forge", _FakeForge()):
            return str(cs.countersign_specialists(
                lg.REPO, 21, expected_head_sha=SHA, specialist_reviewer_ids=act["pins"]["specialist_reviewer_ids"],
                policy_revision=act["pins"]["policy_revision"], why="accepted", actor="cli")["countersign"]["id"])

    def _retry(self) -> list[str]:
        fx._fixtures()[1]._insert_cards(self.home / "kanban.db", WS, [{**_build(head=OTHER), "id": "t_b21r",
                                                                       "offset": 2}])
        _snapshot(head=OTHER)
        lg._finish(lg._round(POLICY, head=OTHER)["sdk"], "pass", "sdk", head=OTHER)
        unit = self._unit()
        self.assertEqual(unit["specialist_review"]["state"], "pass")
        return unit["retry_summary"]["rounds"]

    def test_a_countersigned_rejection_stays_warn_after_the_retry_and_reads_fail_once_revoked(self):
        from factonio.repos import countersign as cs

        lg._finish(lg._round(POLICY)["sdk"], "reject", "sdk")
        signed = self._sign()
        self.assertEqual(self._unit()["specialist_review"]["state"], "countersigned")
        self.assertEqual(self._retry()[0], "warn")
        cs.revoke_countersign(lg.REPO, 21, signed, why="reconsidered", actor="cli")
        self.assertEqual(self._unit()["retry_summary"]["rounds"][0], "fail")

    def test_an_unsigned_rejection_stays_fail_and_a_policy_change_never_repaints_it(self):
        from tests._repo_fixtures import _set_repo_field

        lg._finish(lg._round(POLICY)["sdk"], "reject", "sdk")
        self.assertEqual(self._retry()[0], "fail")
        _set_repo_field("acme-sample", specialist_reviewers=[{**POLICY[0], "brief": "Flag renamed methods."},
                                                             POLICY[1]])
        unit = self._unit()  # the live gate re-decides (stale); the recorded round keeps its own result
        self.assertEqual((unit["specialist_review"]["state"], unit["retry_summary"]["rounds"][0]),
                         ("blocked", "fail"))

    def test_a_countersigned_earlier_round_stays_warn_after_a_later_round_lands(self):
        import time
        from factonio.repos import merge_pr
        from hermes_cli.kanban_db_connect import connect_closing

        lg._finish(TestLandedReview._verified_round(self)["sdk"], "reject", "sdk")
        self._sign()
        fx._fixtures()[1]._insert_cards(self.home / "kanban.db", WS, [{**_build(), "id": "t_b_retry", "offset": 2}])
        with connect_closing(db_path=self.home / "kanban.db") as conn:
            conn.execute("UPDATE tasks SET created_at=? WHERE id='t_b_retry'", (time.time(),))
        lg._finish(TestLandedReview._verified_round(self)["sdk"], "pass", "sdk")
        self.assertEqual(self._unit()["retry_summary"]["rounds"][0], "warn")
        with mock.patch("factonio.repos._run_gh", lg.FakeGh()):
            res = merge_pr(lg.REPO, 21, expected_head_sha=SHA)
        self.assertTrue(res["merged"], res)
        unit = self._unit()
        self.assertEqual((unit["specialist_review"]["state"], unit["retry_summary"]["rounds"][0]), ("pass", "warn"))

    def test_signed_rounds_scales_linearly_for_open_and_landed_countersigned_histories(self):
        from factonio.projections import memo
        from factonio.trail import countersign as tc

        for _ in range(16):
            lg._finish(lg._round(POLICY)["sdk"], "reject", "sdk")
            self._sign()
        memo.clear()
        with mock.patch.object(tc, "specialist_countersign_covers", wraps=tc.specialist_countersign_covers) as covers:
            unit = self._unit()
        self.assertEqual(unit["specialist_review"]["state"], "countersigned")
        self.assertLessEqual(covers.call_count, 20, f"quadratic detail scan: {covers.call_count}")
        lg._finish(TestLandedReview._verified_round(self)["sdk"], "pass", "sdk")
        TestLandedReview._land(self)
        with mock.patch.object(tc, "specialist_countersign_covers", wraps=tc.specialist_countersign_covers) as covers:
            landed = self._unit()
        self.assertEqual(landed["specialist_review"]["state"], "pass")
        self.assertLessEqual(covers.call_count, 20, f"quadratic landed scan: {covers.call_count}")

    def test_multi_unit_countersigns_are_scoped_per_target_without_rebuilding_repo_index(self):
        from factonio.projections import memo
        from factonio.repos import countersign as cs, specialist_gate as sg
        from tests.test_countersign import _FakeForge

        n = 16
        fx._fixtures()[1]._insert_cards(self.home / "kanban.db", WS, [_build(pr=pr) for pr in range(22, 21 + n)])
        for i in range(n):
            pr = 21 + i
            _snapshot(pr=pr)
            lg._finish(lg._round(POLICY, pr=pr)["sdk"], "reject", "sdk")
            with mock.patch.object(cs, "repo_forge", _FakeForge()):
                cs.countersign_specialists(lg.REPO, pr, expected_head_sha=SHA, specialist_reviewer_ids=["sdk"],
                                           policy_revision=lg._revision(POLICY), why="accepted", actor="cli")
        visits = 0
        orig = sg.signed_rounds

        def spy(entry, target, gathered):
            nonlocal visits
            visits += len(gathered[4])
            return orig(entry, target, gathered)

        memo.clear()
        with mock.patch.object(sg, "signed_rounds", side_effect=spy):
            detail = fx._client()[1].get(f"{API}/v2/workstreams/{WS}")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(len(detail.json()["units"]), n)
        self.assertLessEqual(visits, 2 * n)


if __name__ == "__main__":
    unittest.main()
