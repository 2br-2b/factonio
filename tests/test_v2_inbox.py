"""`/v2` inbox and `GET /status` ``attention``: the 6 item kinds built from the memoized workstream views and the
harness snapshot, the flagged trail rows only counted (`audit_count`, `projections/inbox.py`), their order / summary / scope, and the read-only routes
(422 / 503 envelopes, zero writes and sidecars, barrier and host-path scrubbing, `/status` parity).

The Hypothesis properties run where Hypothesis is installed (`tests/property_tests.py` imports the pure one for the
required `property-tests` hook); everything else needs only the Hermes venv."""

from __future__ import annotations

import contextlib
import dataclasses
import json
import sys
import threading
import unittest
from datetime import datetime, timezone
from typing import Any, Iterator, Sequence
from unittest import mock

from tests import test_v2_workstreams as fx
from tests._env import PLUGIN_ROOT, isolated_hermes_home, leaked_threads
from tests._mechanical_verify import _register
from tests.test_mechanical_verify_dashboard import GATE_HEAD, _gate_result

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.projections import actions, inbox, interventions, memo, taxonomy  # noqa: E402
from factonio.projections import repos as proj_repos  # noqa: E402
from factonio.projections import workstreams as ws  # noqa: E402

given, settings, st = fx.given, fx.settings, fx.st  # Hypothesis (home dir already isolated) or ``None`` placeholders

API = fx.API
T0 = fx.T0
SHA = fx.SHA
DIGEST = "f" * 64


def _view(cards: list[dict[str, Any]], **kw: Any) -> ws.WorkstreamView:
    return ws.project_view(fx._facts(cards, **kw))


def _items(cards: list[dict[str, Any]], **kw: Any) -> list[dict[str, Any]]:
    return inbox.workstream_items(_view(cards, **kw))


def _kinds(items: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        out.setdefault(item["kind"], []).append(item)
    return out


def _rejected() -> list[dict[str, Any]]:
    cards = fx._verified_pr_unit()
    cards[1].update(verdict="reject")
    return cards


def _harness_payload(*, worker: bool = False, slug: str = "acme-svc", repo: str = "acme/svc") -> dict[str, Any]:
    facts = proj_repos.HarnessFacts(checkout=True, present=True, digest=DIGEST, commands={})
    return {"repos": [{"slug": slug, "repo": repo, "harness": proj_repos.harness_view(slug, facts, worker=worker)}]}


def _flagged(row_id: str = "d_1", **kw: Any) -> dict[str, Any]:
    row = {"id": row_id, "label": "Change landed", "flag_kinds": ["missing_evidence"], "why": "First line\nsecond",
           "workstream": "ws-a", "repo": "acme-api", "card_id": "t_1", "ts_ms": 5_000, "phase": "merge",
           "is_override": False}
    return {**row, **kw}


def _schemas() -> Any:
    return fx._schemas()


# --- pure core: the 6 kinds ----------------------------------------------------------------------------------------


class TestWorkstreamItems(unittest.TestCase):
    def assert_parity(self, view: ws.WorkstreamView) -> list[dict[str, Any]]:
        items = inbox.workstream_items(view)
        self.assertEqual(view[0]["needs_you_count"], sum(1 for i in items if i["needs_you"]))
        return items

    def test_reply_blocked_carries_the_block_reason_and_no_actions(self):
        cards = [fx._card("t_b1", "build", "blocked", T0, block_kind="needs_input", pr=fx._pr(),
                          block_reason="Which queue should retries use?")]
        view = _view(cards)
        [item] = self.assert_parity(view)
        self.assertEqual((item["kind"], item["needs_you"], item["context"], item["actions"], item["card_id"]),
                         ("reply_blocked", True, "Which queue should retries use?", [], "t_b1"))
        self.assertEqual((item["unit_key"], item["workstream"], item["repo"], item["deep_link"]),
                         (view[0]["units"][0]["key"], "ws-a", "acme/api", "/v2/workstreams/ws-a"))
        self.assertEqual((item["title"], item["created_ms"], item["reason"]), ("t_b1", int(T0 * 1000), "Message · Build"))
        transient = [fx._card("t_b1", "build", "blocked", T0, block_kind="transient", pr=fx._pr())]
        self.assertNotIn("reply_blocked", _kinds(self.assert_parity(_view(transient))))
        landed = [*cards, fx._card("t_b0", "build", "done", T0 - 5, pr=fx._pr())]
        merged = _view(landed, meta={"merged_prs": [{"repo": "acme/api", "number": 7}]})
        self.assertEqual(self.assert_parity(merged), [])
        forge = _view(landed, meta={"change_gates": [fx._gate() | {"state": "merged"}]})  # merged outside Factonio
        self.assertNotIn("reply_blocked", _kinds(self.assert_parity(forge)))
        self.assertEqual(forge[0]["needs_you_count"], 0)

    def test_a_triaged_needs_input_card_is_a_reply_and_makes_the_workstream_need_you(self):
        cards = [fx._card("t_t1", "build", "triage", T0, block_kind="needs_input", block_reason="Which owner?")]
        view = _view(cards)
        [item] = self.assert_parity(view)
        self.assertEqual((item["kind"], item["context"], item["actions"], view[0]["status"]),
                         ("reply_blocked", "Which owner?", [], "needs_you"))
        self.assertFalse(ws.awaits_reply({**cards[0], "block_kind": "transient"}))
        self.assertFalse(ws.awaits_reply({**cards[0], "status": "ready"}))

    def test_approve_design_reuses_the_workstream_design_actions(self):
        [item] = self.assert_parity(_view([fx._card("t_ds", "design", "done", T0)]))
        self.assertEqual((item["kind"], item["needs_you"], item["card_id"], item["reason"]),
                         ("approve_design", True, "t_ds", "Design waits for your approval"))
        self.assertEqual([a["kind"] for a in item["actions"]], ["approve_design", "request_design_revision"])
        self.assertEqual({a["pins"]["card_id"] for a in item["actions"]}, {"t_ds"})
        row = {"id": "d_ok", "decision": "approve_design", "card_id": "t_ds", "is_superseded": False}
        approved = _view([fx._card("t_ds", "design", "done", T0)], meta={"governing_trail": [row]})
        self.assertEqual(self.assert_parity(approved), [])

    def test_publish_change_for_a_verified_local_branch(self):
        local = {"repo": "acme/api", "branch": "feat-x", "head_sha": SHA, "base_branch": "main"}
        cards = [fx._card("t_b1", "build", "done", T0, local_target=local),
                 fx._card("t_vc", "verify-code", "done", T0 + 1, local_target=local, parents=["t_b1"], verdict="pass"),
                 fx._card("t_vb", "verify-behavior", "done", T0 + 2, local_target=local, parents=["t_b1"],
                          verdict="pass")]
        [item] = self.assert_parity(_view(cards))
        self.assertEqual((item["kind"], item["needs_you"], item["unit_key"], item["reason"]),
                         ("publish_change", True, "local:feat-x", "Verified branch ready to publish"))
        [publish] = item["actions"]
        self.assertEqual((publish["kind"], publish["pins"]["branch"], publish["pins"]["expected_head_sha"]),
                         ("publish_change", "feat-x", SHA))

    def test_land_change_only_when_policy_is_ask_and_the_gate_is_green(self):
        [item] = self.assert_parity(_view(fx._verified_pr_unit(), meta={"change_gates": [fx._gate()]}))
        self.assertEqual((item["kind"], item["needs_you"], item["reason"]), ("land_change", True, "Merge Gate ready: land #7"))
        [land] = item["actions"]
        self.assertEqual((land["enabled"], land["pins"]), (True, {"repo": "acme-api", "change_id": 7,
                                                                  "expected_head_sha": SHA, "method": "squash",
                                                                  "workstream": "ws-a"}))
        for name, kw in {"auto": {"merge_policy": "auto", "meta": {"change_gates": [fx._gate()]}},
                         "red gate": {"meta": {"change_gates": [fx._gate(ready=False)]}},
                         "stale gate": {"meta": {"change_gates": [fx._gate(fx.OTHER_SHA)]}},
                         "no gate": {}}.items():
            with self.subTest(name):
                self.assertEqual(self.assert_parity(_view(fx._verified_pr_unit(), **kw)), [])

    def test_review_rejection_needs_you_only_on_an_open_change_without_a_build_retry(self):
        [item] = self.assert_parity(_view(_rejected(), meta=fx.OPEN))
        self.assertEqual((item["kind"], item["needs_you"], item["lane"], item["lane_reason"], item["context"]),
                         ("review_rejection", True, "needs_you", None, "Rejected"))
        self.assertEqual((item["sentence"], item["reason"]), (inbox.SENTENCES["review_rejection"], "AI review rejected"))
        [sign] = item["actions"]
        self.assertEqual((sign["kind"], sign["enabled"]), ("countersign", True))
        retry = [*_rejected(), fx._card("t_b2", "build", "running", T0 + 30, pr=fx._pr(), completed_at=None)]
        [item] = self.assert_parity(_view(retry, meta=fx.OPEN))
        self.assertEqual((item["kind"], item["needs_you"], item["context"], item["sentence"]),
                         ("review_rejection", False, "Retry 2 of 4 is running", "Retry 2 of 4 is running."))
        self.assertEqual((item["lane"], item["lane_reason"], item["reason"]), ("handled", "Retry 2 of 4 is running.", None))
        [sign] = item["actions"]
        self.assertEqual((sign["enabled"], sign["disabled_reason"]), (False, "Retry 2 of 4 is running"))
        [unknown] = inbox.workstream_items(_view(retry, meta={"max_retries": None}))
        self.assertEqual((unknown["context"], unknown["sentence"]), ("Retry 2 is running", "Retry 2 is running."))

    def test_review_rejection_of_a_settled_or_unconfirmed_change_is_maintenance_with_its_action(self):
        cases = {"merged": ([fx._gate() | {"state": "merged"}], "Change #7 was merged on the forge without a countersign."),
                 "closed": ([fx._gate() | {"state": "closed"}], "Change #7 was closed on the forge."),
                 "no snapshot": ([], "Change #7 is not confirmed open on the forge yet; a refresh re-checks it.")}
        for name, (gates, reason) in cases.items():
            with self.subTest(name):
                view = _view(_rejected(), meta={"change_gates": gates})
                [item] = self.assert_parity(view)
                self.assertEqual((item["needs_you"], item["lane"], item["lane_reason"], item["reason"]),
                                 (False, "maintenance", reason, None))
                self.assertEqual([(a["kind"], a["enabled"]) for a in item["actions"]], [("countersign", True)])
                self.assertEqual((view[0]["status"], view[0]["needs_you_count"]), ("attention", 0))
                self.assertEqual(ws.with_attention(view[0], inbox.workstream_refs(view)["units"])["units"][0][
                    "status_line"], reason)
        error = fx._gate(at="2027-02-01T00:00:00+00:00", ok=False) | {"state": None}  # a forge outage never demotes
        [item] = self.assert_parity(_view(_rejected(), meta={"change_gates": [fx._gate(), error]}))
        self.assertEqual(item["lane"], "needs_you")
        closed = _view(_rejected(), meta={**fx.OPEN, "closed": True})
        [item] = self.assert_parity(closed)
        self.assertEqual((item["lane"], item["lane_reason"], item["reason"], closed[0]["active"]),
                         ("maintenance", inbox.CLOSED_REASON, None, False))

    def test_a_review_rejection_reason_names_vendor_verdict_buckets_never_worker_text(self):
        def unit(consensus: str, *lanes: tuple[Any, str], disagree: bool = True, badge: str = "Rejected") -> Any:
            return {"badge": badge, "panel": {"consensus": consensus, "has_disagreement": disagree,
                                              "dissent_lead": "/srv/secret worker text",
                                              "lanes": [{"vendor": v, "verdict": verdict} for v, verdict in lanes]}}

        split = (("openai", "reject"), ("anthropic", "pass"))
        reason = inbox.rejection_reason
        self.assertEqual(reason(unit("reject", *split)), "AI review rejected: openai reject vs anthropic pass")
        self.assertEqual(reason(unit("inconclusive", ("grok", "inconclusive"), (None, "pass"))),
                         "AI review inconclusive: grok inconclusive vs unknown pass")
        self.assertEqual(reason(unit("reject", *split, disagree=False)), "AI review rejected")
        self.assertEqual(reason(unit("pass", *split)), "AI review rejected")
        self.assertEqual(reason(unit("reject", *((f"vendor{i}", "reject") for i in range(9)), ("x", "pass"))),
                         "AI review rejected")  # a lead over 80 characters falls back to the bare word
        self.assertEqual(reason({"badge": "Inconclusive", "panel": None}), "AI review inconclusive")
        item = {"id": "land_change-0123456789abcdef", "kind": "land_change", "needs_you": False, "lane": "handled",
                "title": "T", "sentence": "S", "context": None, "workstream": None, "unit_key": None, "repo": None,
                "card_id": None, "created_ms": None, "deep_link": "/v2/inbox", "actions": [], "in_session": None}
        _schemas().InboxItemV2.model_validate({**item, "reason": None})
        for bad in ({"reason": "Merge Gate ready"}, {"needs_you": True, "lane": "needs_you", "reason": "x" * 81},
                    {"needs_you": True, "lane": "needs_you", "reason": " "}):
            with self.subTest(bad), self.assertRaises(ValueError):
                _schemas().InboxItemV2.model_validate({**item, **bad})

    def test_an_unregistered_repository_has_no_review_rejection_item(self):
        self.assertEqual(self.assert_parity(_view(_rejected(), registered_repo=None)), [])

    def test_review_rejection_carries_an_enabled_revoke_and_countersigned_units_have_none(self):
        unit = {"key": "acme/api#7", "title": "Unit", "state": "attention", "badge": "Rejected", "rounds": [],
                "actions": [actions.countersign_action(repo="acme/api", change_id=7, expected_head_sha=SHA,
                                                       verify_card_ids=["t_vc"]),
                            actions.revoke_countersign_action(repo="acme/api", change_id=7, countersign_id="d_cs")]}
        [item] = inbox.unit_items(unit, {"workstream": "ws-a", "title": "W"}, {"workstream": "ws-a", "repo": None,
                                                                              "deep_link": "/v2/workstreams/ws-a"})
        self.assertEqual([(a["kind"], a["enabled"]) for a in item["actions"]],
                         [("countersign", True), ("revoke_countersign", True)])
        row = {"id": "d_cs1", "decision": "countersign_rejection", "ts": "2026-09-21T12:00:00+00:00",
               "result": "countersigned", "is_superseded": False, "actor": "human",
               "evidence": {"repo": "acme/api", "change_id": 7, "head_sha": SHA, "verify_card_ids": ["t_vc"]}}
        self.assertEqual(self.assert_parity(_view(_rejected(), meta={"governing_trail": [row]})), [])

    def test_ids_are_stable_path_free_and_unique_per_item(self):
        first, again = _items(_rejected()), _items(_rejected())
        self.assertEqual([i["id"] for i in first], [i["id"] for i in again])
        self.assertRegex(first[0]["id"], r"^review_rejection-[0-9a-f]{16}$")
        land = _items(fx._verified_pr_unit(), meta={"change_gates": [fx._gate()]})
        self.assertNotEqual(land[0]["id"], first[0]["id"])


class TestRequestKey(unittest.TestCase):
    """`interventions.request_key`: one opaque key per request, derived from facts the inbox already loaded."""

    @staticmethod
    def _brief(event: Any, rows: Sequence[dict[str, Any]] = (), card: str = "t_k1", **kw: Any) -> dict[str, Any]:
        block = {"event": event, "rows": list(rows), "replies_since": kw.pop("replies", 0)}
        return interventions.reply_brief("blocked", card, "Define: k", block, kw.pop("reason", "Which?"), "Which?")

    def test_one_block_keeps_its_key_and_every_other_request_differs(self):
        request = {"schema": 1, "run_id": 3, "kind": "decision", "headline": "Which?", "why": "w", "options": [
            {"id": "reply", "label": "Keep private", "consequence": "c"}, {"id": "b", "label": "Wait", "consequence": "c"}],
            "recommendation": {"option_id": "b", "why": "w"}, "attempts": [], "evidence": []}
        row = {"id": "d_q1", "decision": "intervention_request", "evidence": request, "superseded": False}
        event = {"id": 40, "run_id": 3, "kind": "blocked", "payload": {}}
        key = self._brief(event, [row])["request_key"]
        self.assertRegex(key, r"\Ak[0-9a-f]{20}\Z")
        # Wording, comments since and the message never move it: the same request, read again.
        self.assertEqual({self._brief(event, [row], replies=4, reason="Other words")["request_key"]}, {key})
        others = [self._brief({**event, "id": 41}, [row]), self._brief({**event, "run_id": 4},
                  [{**row, "evidence": {**request, "run_id": 4}}]), self._brief(event, [{**row, "id": "d_q2"}]),
                  self._brief(event, [row], card="t_k2"), self._brief(event)]
        self.assertEqual(len({key, *(o["request_key"] for o in others)}), 6)
        for event_ in (None, {**event, "id": "40"}):  # no block event with an integer id: no identity, null
            self.assertIsNone(self._brief(event_, [row])["request_key"])
        self.assertIsNone(self._brief(event, [row], card=None)["request_key"])
        # A decision serves its option drafts, then the one generic draft (its id never an option's).
        drafts = [(r["id"], r["generic"]) for r in self._brief(event, [row])["responses"]]
        self.assertEqual(drafts, [("reply", False), ("b", False), ("_reply", True)])
        self.assertEqual([r["generic"] for r in self._brief(event)["responses"]], [True])  # a legacy message

    def test_run_less_blocks_each_get_their_own_key(self):
        """A run-less (legacy) block still has an identity: its card and block event, so blocks 40 and 41 differ."""
        keys = [self._brief({"id": i, "run_id": None, "kind": "blocked", "payload": {}})["request_key"]
                for i in (40, 41)]
        for k in keys:
            self.assertRegex(k, r"\Ak[0-9a-f]{20}\Z")
        self.assertNotEqual(*keys)
        again = self._brief({"id": 40, "run_id": None, "kind": "blocked", "payload": {}}, replies=2, reason="x")
        self.assertEqual(again["request_key"], keys[0])
        # The documented `null` example is a block lacking a card id or an integer block event id, never a run-less one.
        doc = (PLUGIN_ROOT / "docs" / "cli-and-tools.md").read_text(encoding="utf-8")
        self.assertIn("`null` without a stable identity, e.g. a block lacking a card id or an integer block event id:", doc)
        self.assertNotIn("block without a run", doc)

    def test_a_gate_key_moves_with_its_pinned_version_and_the_brief_reads_no_store(self):
        with mock.patch("sqlite3.connect", side_effect=AssertionError("no I/O")):
            [land] = _items(fx._verified_pr_unit(), meta={"change_gates": [fx._gate()]})
            moved = inbox.make_item("land_change", ("ws-a", "pr:7"), title="t", deep_link="/v2/workstreams/ws-a",
                                    actions_=[{**land["actions"][0], "pins": {"expected_head_sha": "f" * 40}}])
        again = _items(fx._verified_pr_unit(), meta={"change_gates": [fx._gate()]})[0]["intervention"]
        keys = [land["intervention"]["request_key"], again["request_key"], moved["intervention"]["request_key"]]
        self.assertEqual((keys[0] == keys[1], keys[0] == keys[2], land["intervention"]["responses"]), (True, False, []))
        twice = {**land["intervention"], "responses": [{"id": i, "label": "l", "effect": "e", "draft": "d",
                                                        "generic": True} for i in ("x", "y")]}
        with self.assertRaises(ValueError):
            _schemas().InterventionV2.model_validate(twice)


class TestHarnessItems(unittest.TestCase):
    def test_approve_harness_pins_the_live_digest_and_is_disabled_for_workers(self):
        [item] = inbox.harness_items(_harness_payload(), lambda _r: True, active={"acme/svc"})
        self.assertEqual((item["kind"], item["needs_you"], item["repo"], item["deep_link"]),
                         ("approve_harness", True, "acme-svc", "/v2/repos/acme-svc/harness"))
        self.assertEqual(item["context"], "no owner approval is recorded")
        [approve] = item["actions"]
        self.assertEqual((approve["pins"], approve["enabled"]), ({"expected_digest": DIGEST}, True))
        [worker] = inbox.harness_items(_harness_payload(worker=True), lambda _r: True, active={"acme-svc"})
        self.assertTrue(worker["needs_you"])
        [idle] = inbox.harness_items(_harness_payload(), lambda _r: True, active={"acme/api"})
        self.assertEqual((idle["needs_you"], idle["lane"], idle["lane_reason"], idle["actions"][0]["enabled"]),
                         (False, "maintenance", inbox.IDLE_HARNESS_REASON, True))
        self.assertEqual(worker["actions"][0]["enabled"], False)
        self.assertIn("owner-only", worker["actions"][0]["disabled_reason"])
        self.assertEqual(inbox.harness_items(_harness_payload(), lambda _r: False), [])
        revoke_only = {"repos": [{"slug": "acme-svc", "harness": {
            "actions": [actions.revoke_harness_action(slug="acme-svc")], "live_digest": DIGEST, "reason": None}}]}
        self.assertEqual(inbox.harness_items(revoke_only, lambda _r: True), [])


class TestBuildInbox(unittest.TestCase):
    def _views(self) -> list[ws.WorkstreamView]:
        running = [fx._card("t_r", "build", "running", T0 + 50, pr=fx._pr(8))]
        return [_view(_rejected(), meta=fx.OPEN), _view([*running, *fx._verified_pr_unit()], meta=fx.OPEN),
                _view([fx._card("t_ds", "design", "done", T0 + 40)])]

    def test_order_summary_preview_and_version(self):
        flagged = [_flagged(f"d_{i}", ts_ms=1000 + i) for i in range(6)]
        payload = {"repos": [*_harness_payload()["repos"], *_harness_payload(slug="acme-api", repo="acme/api")["repos"]]}
        body = inbox.build_inbox("global", self._views(), payload, flagged, 1)
        _schemas().InboxResponse.model_validate(body)
        items = body["items"]
        needs = [i for i in items if i["needs_you"]]
        self.assertEqual(body["summary"]["need_you_count"], len(needs))
        self.assertEqual(body["summary"]["preview"], [{"kind": i["kind"], "title": i["title"]} for i in needs[:5]])
        self.assertEqual((body["summary"]["running_count"], body["summary"]["audit_count"]), (1, 6))
        self.assertNotIn("audit_finding", _kinds(items))
        self.assertEqual(items, inbox.order_items(reversed(items)))
        dated = [i["created_ms"] for i in needs if i["created_ms"] is not None]
        self.assertEqual(dated, sorted(dated, reverse=True))
        self.assertEqual(needs[-1]["kind"], "approve_harness")  # undated needs-you items sort last
        self.assertEqual(needs[-1]["repo"], "acme-api")  # a running workstream waits on it; acme-svc is idle
        self.assertEqual([(i["kind"], i["lane"], i["repo"]) for i in items[len(needs):]],
                         [("approve_harness", "maintenance", "acme-svc")])
        self.assertEqual((body["summary"]["need_you_count"], body["summary"]["maintenance_count"]), (4, 1))
        self.assertEqual(body["version"], inbox.build_inbox("global", self._views(), payload, flagged, 1)["version"])
        self.assertEqual(len({i["id"] for i in items}), len(items))
        retry = [*_rejected(), fx._card("t_b2", "build", "running", T0 + 30, pr=fx._pr(), completed_at=None)]
        later = inbox.build_inbox("global", [_view(retry, meta=fx.OPEN), *self._views()[2:]], {"repos": []}, [], 1)
        self.assertEqual([i["needs_you"] for i in later["items"]], [True, False])
        mixed = [inbox.make_item("reply_blocked", (n,), title="t", deep_link="/x", lane=lane, created_ms=ms)
                 for n, (lane, ms) in enumerate([("maintenance", 9), ("handled", 5), ("needs_you", 1), ("handled", 7)])]
        self.assertEqual([(i["lane"], i["created_ms"]) for i in inbox.order_items(mixed)],
                         [("needs_you", 1), ("handled", 7), ("handled", 5), ("maintenance", 9)])
        with self.assertRaises(ValueError):
            inbox.make_item("reply_blocked", (0,), title="t", deep_link="/x", lane="later")

    def test_session_scope_keeps_only_its_repositories_and_workstreams(self):
        views = [_view(_rejected(), meta=fx.OPEN, audit=[_flagged("d_in")]), *self._views()[1:]]
        flagged = [_flagged("d_in"), _flagged("d_out", workstream="ws-other")]
        payload = {"repos": [*_harness_payload()["repos"], *_harness_payload(slug="acme-api", repo="acme/api")["repos"]]}
        body = inbox.build_inbox("session", views, payload, flagged, 0)
        kinds = _kinds(body["items"])
        self.assertEqual([i["repo"] for i in kinds["approve_harness"]], ["acme-api"])
        self.assertNotIn("audit_finding", kinds)
        self.assertEqual(body["summary"]["audit_count"], 1)  # the session's own workstream finding only
        empty = inbox.build_inbox("session", [], payload, flagged, 0)
        self.assertEqual((empty["items"], empty["summary"]), ([], {"need_you_count": 0, "running_count": 0,
                                                                   "audit_count": 0, "preview": [],
                                                                   "outside_need_you_count": None,
                                                                   "maintenance_count": 0}))
        everything = inbox.build_inbox("global", [], payload, flagged, 0)
        self.assertEqual((len(everything["items"]), everything["summary"]["audit_count"]), (2, 2))
        merged = inbox.build_inbox("global", views, payload, flagged, 0)
        self.assertEqual((_kinds(merged["items"]).get("audit_finding"), merged["summary"]["audit_count"]), (None, 2))

    def test_workstream_less_replies_have_no_workstream_or_unit(self):
        loose = ws.loose_replies([fx._card("t_l2", "build", "triage", T0 + 9, block_kind="needs_input"),
                                  fx._card("t_l1", "build", "blocked", T0, block_kind="needs_input",
                                           block_reason="Pick a region"),
                                  fx._card("t_l3", "build", "blocked", T0, block_kind="transient")], {})
        body = inbox.build_inbox("global", [], {"repos": []}, [], 0, loose=loose)
        _schemas().InboxResponse.model_validate(body)
        self.assertEqual([(i["card_id"], i["workstream"], i["unit_key"], i["repo"], i["context"], i["deep_link"],
                           i["actions"]) for i in body["items"]],
                         [("t_l2", None, None, None, None, inbox.LOOSE_LINK, []),
                          ("t_l1", None, None, None, "Pick a region", inbox.LOOSE_LINK, [])])

    def test_a_workstream_audit_finding_is_counted_never_an_item_or_needs_you(self):
        view = _view([fx._card("t_b", "build", "done", T0, pr=fx._pr())], audit=[_flagged()])
        self.assertEqual(inbox.workstream_items(view), [])
        self.assertEqual((view[0]["needs_you_count"], view[0]["status"], view[0]["audit_count"]), (0, "waiting", 1))
        for scope in ("global", "session"):
            body = inbox.build_inbox(scope, [view], {"repos": []}, [_flagged()], 0)
            self.assertEqual((body["items"], body["summary"]["need_you_count"], body["summary"]["audit_count"]),
                             ([], 0, 1))


# --- lanes: honest needs-you ---------------------------------------------------------------------------------------

_LIFECYCLES: dict[str, list[dict[str, Any]]] = {
    "open": [fx._gate()], "merged": [fx._gate() | {"state": "merged"}], "closed": [fx._gate() | {"state": "closed"}],
    "unknown": [], "error": [fx._gate(ok=False) | {"state": None}]}


def _lane_view(index: int, lifecycle: str, closed: bool, active: bool, retry: bool) -> ws.WorkstreamView:
    """A workstream with one rejected unit on Change #7 whose stored state is ``lifecycle``."""
    cards = _rejected()
    if retry:
        cards.append(fx._card("t_b2", "build", "running", T0 + 30, pr=fx._pr(), completed_at=None))
    if active:
        cards.append(fx._card("t_df", "define", "ready", T0 + 40))
    meta = {"change_gates": _LIFECYCLES[lifecycle], "closed": closed}
    return ws.project_view(dataclasses.replace(fx._facts(cards, meta=meta), workstream=f"ws-{index}"))


def _rejection_lane(lifecycle: str, closed: bool, retry: bool) -> str:
    if closed or lifecycle in ("merged", "closed"):
        return "maintenance"
    return "handled" if retry else "needs_you" if lifecycle == "open" else "maintenance"


def _owner_view(number: int, gates: list[dict[str, Any]]) -> ws.WorkstreamView:
    """A finished workstream (no live card) whose Change ``number`` holds an uncountersigned rejection."""
    pr = fx._pr(number)
    cards = [fx._card("t_b1", "build", "done", T0, pr=pr),
             fx._card("t_vc", "verify-code", "done", T0 + 10, pr=pr, parents=["t_b1"], verdict="reject"),
             fx._card("t_vb", "verify-behavior", "done", T0 + 11, pr=pr, parents=["t_b1"], verdict="pass")]
    facts = fx._facts(cards, meta={"change_gates": [g | {"change_id": number} for g in gates]},
                      gate_targets=[fx._target(change_id=number)])
    return ws.project_view(dataclasses.replace(facts, workstream=f"ws-{number}"))


def _owner_store() -> list[ws.WorkstreamView]:
    """The owner store of the diagnosis: #307 / #314 forge-merged, #52 / #14 without a stored snapshot."""
    merged = _LIFECYCLES["merged"]
    return [_owner_view(307, merged), _owner_view(314, merged), _owner_view(52, []), _owner_view(14, [])]


class TestLanes(unittest.TestCase):
    def test_the_owner_store_needs_nothing_and_lists_five_maintenance_items(self):
        payload = _harness_payload(slug="tozes-factonio", repo="tozes/factonio")  # no workstream on that repo
        body = inbox.build_inbox("global", _owner_store(), payload, [], 0)
        _schemas().InboxResponse.model_validate(body)
        summary = body["summary"]
        self.assertEqual((summary["need_you_count"], summary["maintenance_count"], summary["preview"]), (0, 5, []))
        self.assertEqual({i["lane"] for i in body["items"]}, {"maintenance"})
        self.assertEqual({i["lane_reason"] for i in body["items"] if i["kind"] == "approve_harness"},
                         {inbox.IDLE_HARNESS_REASON})
        self.assertIn("Change #307 was merged on the forge without a countersign.",
                      {i["lane_reason"] for i in body["items"]})
        self.assertTrue(all(i["actions"][0]["enabled"] for i in body["items"]))  # every action stays served
        self.assertEqual({d["status"] for d, _ in _owner_store()}, {"attention"})
        self.assertEqual([t["change_id"] for t in inbox.countersign_refresh_targets(_owner_store())], [307, 314, 52, 14])
        confirmed = _owner_view(52, _LIFECYCLES["open"])  # the refresh confirmed #52 still open: promoted
        self.assertEqual([t["change_id"] for t in inbox.countersign_refresh_targets([confirmed])], [52])  # due later
        promoted = inbox.build_inbox("global", [*_owner_store()[:2], confirmed], payload, [], 0)
        self.assertEqual((promoted["summary"]["need_you_count"], promoted["summary"]["maintenance_count"]), (1, 3))

    def test_wire_lane_defaults_from_needs_you_and_must_agree_with_it(self):
        schemas = _schemas()
        item = inbox.make_item("reply_blocked", ("x",), title="t", deep_link="/x")
        old = {k: v for k, v in item.items() if k not in ("lane", "lane_reason")}  # an older gateway's item
        self.assertEqual(schemas.InboxItemV2.model_validate(old).lane, "needs_you")
        self.assertEqual(schemas.InboxItemV2.model_validate({**old, "needs_you": False}).lane, "handled")
        for bad in ({**item, "lane": "maintenance"}, {**item, "needs_you": False}, {**item, "lane": "later"}):
            with self.subTest(bad=bad["lane"]), self.assertRaises(ValueError):
                schemas.InboxItemV2.model_validate(bad)
        body = inbox.build_inbox("global", [], _harness_payload(), [], 0)
        schemas.InboxResponse.model_validate(body)
        for summary in ({**body["summary"], "maintenance_count": 0}, {**body["summary"], "maintenance_count": -1}):
            with self.subTest(summary=summary), self.assertRaises(ValueError):
                schemas.InboxResponse.model_validate({**body, "summary": summary})
        payload = taxonomy.taxonomy_payload()
        schemas.TaxonomyResponse.model_validate(payload)
        self.assertEqual([(e["code"], e["label"]) for e in payload["inbox_lanes"]],
                         [("needs_you", "Needs you"), ("handled", "Being handled"), ("maintenance", "Maintenance")])

    def test_bare_refresh_offers_every_countersign_change_to_the_ttl_selector(self):
        with _home():
            api, client = fx._client()
            views = [*_owner_store(), _owner_view(400, _LIFECYCLES["open"])]
            with mock.patch.object(api._projection_workstreams, "load_views", return_value=views), \
                    mock.patch.object(api._repos, "kick_gate_refresh_if_due", return_value=object()) as gate:
                res = client.post(f"{API}/v2/refresh", json={})
            self.assertEqual((res.status_code, res.json()["gate_refresh_kicked"]), (202, True))
            self.assertEqual([t["change_id"] for t in gate.call_args.args[0]], [307, 314, 52, 14, 400])
            down = api._projection_watermark.StoreUnavailableError("store unavailable")
            with mock.patch.object(api._projection_workstreams, "load_views", side_effect=down), \
                    mock.patch.object(api._repos, "kick_gate_refresh_if_due") as gate:
                res = client.post(f"{API}/v2/refresh", json={})
            self.assertEqual((res.status_code, res.json()["gate_refresh_kicked"]), (202, False))
            gate.assert_not_called()


_PR7 = {"repo": "acme/sample", "pr_number": 7, "head_sha": GATE_HEAD}


def _seed_rejection(home: Any) -> None:
    """Registered ``acme/sample``: a finished Build of Change #7 whose Code Check rejected it (no live card)."""
    _register(home)
    _insert(home, "ws-r", [
        {"id": "t_b", "title": "[build] Unit", "status": "done", "skill": "factonio:build", "offset": 1, "meta": _PR7},
        {"id": "t_vc", "title": "[verify:code] Unit", "status": "done", "skill": "factonio:verify-code", "offset": 2,
         "meta": {**_PR7, "verdict": "reject"}},
        {"id": "t_vb", "title": "[verify:behavior] Unit", "status": "done", "skill": "factonio:verify-behavior",
         "offset": 3, "meta": {**_PR7, "verdict": "pass"}}], links=[("t_b", "t_vc"), ("t_b", "t_vb")])


def _capture(gate: dict[str, Any], at: Any = None) -> Any:
    from factonio.repos.pr_gate import capture_change_gate_snapshot

    with mock.patch("factonio.trail.gate_snapshots.datetime") as clock:
        clock.now.return_value = at or datetime.now(timezone.utc)
        return capture_change_gate_snapshot("acme/sample", 7, gate, source="change_gate")


def _fresh_reads() -> dict[str, Any]:
    """``/v2/inbox``, ``/status`` and both workstream reads of a freshly started API (empty projection memo)."""
    memo.clear()
    _, client = fx._client()
    return {path: client.get(f"{API}{path}").json()
            for path in ("/v2/inbox", "/status", "/v2/workstreams", "/v2/workstreams/ws-r")}


class TestStoredChangeLifecycle(unittest.TestCase):
    """The real snapshot write -> disk -> projection path (only the forge is stubbed)."""

    def assert_needs_you(self, reads: dict[str, Any], lane: str, state: str) -> None:
        inbox_body, detail = reads["/v2/inbox"], reads["/v2/workstreams/ws-r"]
        [item] = inbox_body["items"]
        needs = int(lane == "needs_you")
        self.assertEqual((item["kind"], item["lane"], detail["units"][0]["change"]["state"]),
                         ("review_rejection", lane, state))
        summary = inbox_body["summary"]
        self.assertEqual((summary["need_you_count"], summary["maintenance_count"], len(summary["preview"])),
                         (needs, 1 - needs, needs))
        self.assertEqual(reads["/status"]["attention"], summary)
        self.assertEqual((reads["/v2/workstreams"]["workstreams"][0]["needs_you_count"], detail["needs_you_count"]),
                         (needs, needs))

    def test_a_failed_forge_read_keeps_the_stored_open_state_across_restarts(self):
        from factonio.trail import read_gate_snapshot

        with _home() as home:
            _seed_rejection(home)
            self.assert_needs_you(_fresh_reads(), "maintenance", "unknown")
            _capture(_gate_result(), datetime(2027, 1, 1, tzinfo=timezone.utc))
            self.assert_needs_you(_fresh_reads(), "needs_you", "open")
            _capture({"ok": False, "error": "connection timed out"}, datetime(2027, 1, 2, tzinfo=timezone.utc))
            stored = read_gate_snapshot("acme-sample", 7)
            self.assertEqual((stored["ok"], stored["error_kind"], stored["state"], stored["checked_at"],
                              stored["last_ok_at"], stored["head_sha"], stored["ci"]["checks"]),
                             (False, "unreachable", "open", "2027-01-02T00:00:00.000000Z", "2027-01-01T00:00:00.000000Z",
                              None, []))
            self.assert_needs_you(_fresh_reads(), "needs_you", "open")
            self.assertTrue((home / "plugin-data" / "factonio" / "pr-gates").is_dir())

    def test_bare_refresh_rechecks_a_due_open_countersign_change_and_demotes_it_once_settled(self):
        import factonio.repos as repos_facade
        from factonio.repos import gate_refresh

        for forge_state in ("MERGED", "CLOSED"):
            with self.subTest(forge_state), _home() as home:
                _seed_rejection(home)
                _capture(_gate_result())  # fresh: the TTL throttles it
                api, client = fx._client()
                live = mock.Mock(return_value=_gate_result(state=forge_state))
                with mock.patch.object(repos_facade, "inspect_pr_gate", live):
                    res = client.post(f"{API}/v2/refresh", json={})
                    self.assertEqual((res.status_code, res.json()["gate_refresh_kicked"]), (202, False))
                    _capture(_gate_result(), datetime(2020, 1, 1, tzinfo=timezone.utc))  # overdue
                    self.assert_needs_you(_fresh_reads(), "needs_you", "open")
                    res = client.post(f"{API}/v2/refresh", json={})
                    self.assertEqual((res.status_code, res.json()["gate_refresh_kicked"]), (202, True))
                    gate_refresh._WORKER["thread"].join(10)
                self.assertEqual(live.call_count, 1)
                self.assert_needs_you(_fresh_reads(), "maintenance", forge_state.lower())
                [item] = _fresh_reads()["/v2/inbox"]["items"]
                self.assertTrue(item["lane_reason"].startswith(f"Change #7 was {forge_state.lower()} on the forge"))


class TestProjectionCacheGrain(unittest.TestCase):
    """Per-workstream gate snapshot freshness and one `config.yaml` policy read per repository per batch."""

    def _seed(self, home: Any) -> None:
        _seed_rejection(home)
        _insert(home, "ws-q", [{"id": "t_q8", "title": "[build] Unit", "status": "done", "skill": "factonio:build",
                                "offset": 4, "meta": {**_PR7, "pr_number": 8}}])

    def test_a_gate_write_re_projects_only_the_workstream_that_reads_it(self):
        from factonio.repos.pr_gate import capture_change_gate_snapshot

        with _home() as home:
            self._seed(home)
            self.assertEqual(fx._grain_read()[0], ["ws-q", "ws-r"])
            capture_change_gate_snapshot("acme/sample", 99, _gate_result(), source="change_gate")  # read by none
            self.assertEqual(fx._grain_read()[0], [])
            _capture(_gate_result())
            projected, views = fx._grain_read()
            self.assertEqual((projected, views["ws-r"]["units"][0]["change"]["state"]), (["ws-r"], "open"))
            self.assertEqual(fx._grain_read(), ([], views))
            memo.clear()
            self.assertEqual(fx._grain_read()[1], views)

    def test_a_gate_write_racing_a_projection_is_never_served_stale(self):
        real, writes = ws._project_batch, []

        def racing(names: list[str], *args: Any) -> Any:
            out = real(names, *args)
            for gate, day in writes:
                _capture(gate, datetime(2027, 1, day, tzinfo=timezone.utc))  # lands after the projection's read
            writes.clear()
            return out

        with _home() as home:
            self._seed(home)
            writes.append((_gate_result(), 1))
            with mock.patch.object(ws, "_project_batch", side_effect=racing):
                ws.load_scope(None)  # cold: no prior read set, so the moved global token marks every view unsure
            projected, views = fx._grain_read()
            self.assertEqual((projected, views["ws-r"]["units"][0]["change"]["state"]), (["ws-q", "ws-r"], "open"))
            _capture(_gate_result(), datetime(2027, 1, 2, tzinfo=timezone.utc))
            writes.append(({"ok": False, "error": "connection timed out"}, 3))
            with mock.patch.object(ws, "_project_batch", side_effect=racing):
                self.assertEqual(len(ws.load_scope(None).views), 2)  # warm: ws-r alone re-projects, raced again
            projected, views = fx._grain_read()
            self.assertEqual(projected, ["ws-r"])
            memo.clear()
            self.assertEqual(fx._grain_read()[1], views)

    def test_a_gate_write_before_the_projection_read_never_outlives_its_deletion(self):
        from factonio.repos.pr_gate import capture_change_gate_snapshot
        from factonio.trail.gate_snapshots import gate_snapshot_key

        real = ws._project_batch

        def racing(names: list[str], *args: Any) -> Any:
            _capture(_gate_result())  # lands after the version was selected, before the projection reads it
            return real(names, *args)

        for evict in (False, True):
            with self.subTest(evict=evict), _home() as home:
                self._seed(home)
                capture_change_gate_snapshot("acme/sample", 99, _gate_result(), source="change_gate")  # read by none
                absent = fx._grain_read()[1]["ws-r"]
                if evict:  # warm: the version is reused, only its memo entry is gone
                    memo.clear()
                else:  # changed read set (a summary key ws-r reads appears): a fresh version
                    ws._GRAINS["ws-r"] = ws._GRAINS["ws-r"]._replace(token=None, grain=None)
                with mock.patch.object(ws, "_project_batch", side_effect=racing):
                    raced = {d["workstream"]: d for d, _ in ws.load_scope(None).views}["ws-r"]
                self.assertEqual(raced["units"][0]["change"]["state"], "open")
                (ws.trail.gate_snapshots_dir() / f"{gate_snapshot_key('acme/sample', 7)}.json").unlink()
                self.assertEqual(fx._grain_read()[1]["ws-r"], absent)  # the pr-gates/ listing is back to before

    def test_each_batch_reads_a_repositorys_policy_once(self):
        with _home() as home:
            self._seed(home)
            with mock.patch.object(ws.config, "resolve_merge_method", wraps=ws.config.resolve_merge_method) as method, \
                    mock.patch.object(ws.config, "resolve_merge_policy", wraps=ws.config.resolve_merge_policy) as policy:
                self.assertEqual(fx._grain_read()[0], ["ws-q", "ws-r"])
            self.assertEqual((method.call_count, policy.call_count), (1, 1))


@unittest.skipIf(given is None, "Hypothesis is not installed (the property-tests hook runs these)")
class TestLaneProperties(unittest.TestCase):
    if given is not None:
        @settings(max_examples=120, deadline=None, derandomize=True, database=None)
        @given(st.lists(st.tuples(st.sampled_from(sorted(_LIFECYCLES)), st.booleans(), st.booleans(), st.booleans()),
                        min_size=1, max_size=4))
        def test_lanes_counts_and_status_over_lifecycle_closed_active_and_retry(self, raw):
            views = [_lane_view(i, *row) for i, row in enumerate(raw)]
            payload = {"repos": [*_harness_payload(slug="acme-api", repo="acme/api")["repos"], *_harness_payload()["repos"]]}
            running = sum(d["running_count"] for d, _ in views)
            body = inbox.build_inbox("global", views, payload, [], running)  # pure: the hook runs without pydantic
            items = body["items"]
            self.assertTrue(all(i["needs_you"] == (i["lane"] == "needs_you") for i in items))
            self.assertEqual(items, inbox.order_items(reversed(items)))
            for (detail, _), (lifecycle, closed, active, retry) in zip(views, raw, strict=True):
                mine = [i for i in items if i["workstream"] == detail["workstream"]]
                [rejection] = [i for i in mine if i["kind"] == "review_rejection"]
                self.assertEqual(rejection["lane"], _rejection_lane(lifecycle, closed, retry))
                self.assertEqual(rejection["lane_reason"] is None, rejection["lane"] == "needs_you")
                self.assertEqual(rejection["actions"][0]["kind"], "countersign")
                self.assertEqual(detail["needs_you_count"], sum(1 for i in mine if i["needs_you"]))
                self.assertEqual(detail["status"] == "needs_you", detail["needs_you_count"] > 0)
                self.assertEqual(detail["active"], not closed and (active or retry))
            harness = {i["repo"]: i["lane"] for i in items if i["kind"] == "approve_harness"}
            waiting = "needs_you" if any(d["active"] for d, _ in views) else "maintenance"
            self.assertEqual(harness, {"acme-api": waiting, "acme-svc": "maintenance"})
            self.assertEqual(body["summary"]["maintenance_count"], sum(1 for i in items if i["lane"] == "maintenance"))
            read = ws.ScopeRead(views, running, [], [], None)  # `/status.attention` is this global summary
            self.assertEqual(inbox.scope_inbox(read, False, payload)["summary"], body["summary"])


def _cards_and_rows() -> Any:
    return st.tuples(fx._cards_strategy(), st.sampled_from(("ask", "auto")), st.booleans())


@unittest.skipIf(given is None, "Hypothesis is not installed (the property-tests hook runs these)")
class TestV2InboxProperties(unittest.TestCase):
    if given is not None:
        @settings(max_examples=120, deadline=None, derandomize=True, database=None)
        @given(st.lists(_cards_and_rows(), min_size=0, max_size=4), st.integers(0, 8), st.booleans())
        def test_summary_and_workstream_parity(self, raw, flags, worker):
            views, flagged = [], []
            for index, (cards, policy, merged) in enumerate(raw):
                meta = {"merged_prs": [{"repo": "acme/api", "number": 1}] if merged else [], "change_gates": [fx._gate()]}
                audit = [_flagged(f"a_{index}_{n}", workstream=f"ws-{index}") for n in range(index % 3)]
                facts = dataclasses.replace(fx._facts(fx._build_cards(cards), meta=meta, merge_policy=policy),
                                            workstream=f"ws-{index}")
                views.append(ws.project_view(dataclasses.replace(facts, audit=audit)))
                clean = ws.project_view(facts)[0]  # audit rows never inflate needs-you or move the status
                self.assertEqual((views[-1][0]["needs_you_count"], views[-1][0]["status"], views[-1][0]["audit_count"]),
                                 (clean["needs_you_count"], clean["status"], len(audit)))
                flagged += audit
            flagged += [_flagged(f"d_{i}", workstream=f"wsf-{i % 3}", ts_ms=i) for i in range(flags)]
            running = sum(d["running_count"] for d, _ in views)
            body = inbox.build_inbox("global", views, _harness_payload(worker=worker), flagged, running)
            session = inbox.build_inbox("session", views, _harness_payload(worker=worker), flagged, running)
            self.assertEqual((body["summary"]["audit_count"], session["summary"]["audit_count"]),
                             (len(flagged), sum(d["audit_count"] for d, _ in views)))
            self.assertNotIn("audit_finding", {i["kind"] for i in [*body["items"], *session["items"]]})
            needs = [i for i in body["items"] if i["needs_you"]]
            self.assertEqual(body["summary"]["need_you_count"], len(needs))
            self.assertEqual(body["summary"]["preview"], [{"kind": i["kind"], "title": i["title"]} for i in needs[:5]])
            self.assertEqual(body["items"][:len(needs)], needs)
            for view in views:
                detail = view[0]
                mine = [i for i in needs if i["workstream"] == detail["workstream"]]
                self.assertEqual(detail["needs_you_count"], len(mine))
                self.assertEqual(detail["status"] == "needs_you", bool(mine))
                summary = ws.summary_of(detail, inbox.workstream_needs(view))  # the same items, ids included
                self.assertEqual(summary["needs"], [{"item_id": i["id"], "kind": i["kind"], "title": i["title"],
                                                     "unit_key": i["unit_key"]} for i in mine[:3]])
                refs = inbox.workstream_refs(view)
                attached = ws.with_attention(detail, refs["units"])
                for unit in attached["units"]:  # each unit `need` is its first needs-you inbox item, ids included
                    first = next((i for i in mine if i["unit_key"] == unit["key"]), None)
                    self.assertEqual(unit["need"], None if first is None else {"item_id": first["id"],
                                                                               "kind": first["kind"]})
                    self.assertTrue(unit["status_line"].strip() and len(unit["status_line"]) <= ws.STATUS_LINE_MAX)
                framing = next((i for i in mine if i["unit_key"] is None), None)
                self.assertEqual(refs["framing_need"], None if framing is None else {"item_id": framing["id"],
                                                                                     "kind": framing["kind"]})
            focus = ws.FocusRead(frozenset(), views[::2], running, [])
            read = ws.ScopeRead(views, running, [], flagged, focus)
            mine = inbox.scope_inbox(read, True, _harness_payload(worker=worker))
            marked = inbox.scope_inbox(read, False, _harness_payload(worker=worker))
            self.assertEqual((body["summary"]["outside_need_you_count"], marked["summary"]), (None, body["summary"]))
            self.assertEqual(mine["summary"]["outside_need_you_count"],
                             body["summary"]["need_you_count"] - mine["summary"]["need_you_count"])
            self.assertEqual({i["id"] for i in marked["items"] if i["in_session"]}, {i["id"] for i in mine["items"]})
            self.assertEqual([{**i, "in_session": None} for i in marked["items"]], body["items"])


# --- routes ------------------------------------------------------------------------------------------------------


@contextlib.contextmanager
def _home() -> Iterator[Any]:
    memo.clear()
    proj_repos.clear_doctor_memo()
    with isolated_hermes_home() as home, mock.patch.object(proj_repos.config, "in_worker_context", return_value=False):
        yield home
    memo.clear()


def _insert(home: Any, workstream: str, rows: list[dict[str, Any]], links: Sequence[tuple[str, str]] = ()) -> None:
    fx._fixtures()[1]._insert_cards(home / "kanban.db", workstream, rows, links=list(links))


def _blocked(cid: str = "t_q", title: str = "[build] Retry queue", reason: str = "Which queue?",
             offset: int = 0) -> dict[str, Any]:
    return {"id": cid, "title": title, "status": "blocked", "skill": "factonio:build", "offset": offset,
            "block_kind": "needs_input", "result": reason, "body": "RAW-KANBAN-BODY must stay private"}


def _seed_mixed(home: Any) -> None:
    _insert(home, "ws-in", [_blocked(), {"id": "t_ds", "title": "[design] Flow", "status": "done",
                                         "skill": "factonio:design", "offset": 1}])
    _insert(home, "ws-run", [{"id": "t_run", "title": "[build] Busy", "status": "running", "skill": "factonio:build",
                              "offset": 2, "meta": {"repo": "acme/api", "pr_number": 3}}])


class TestV2InboxRoutes(unittest.TestCase):
    def _get(self, client: Any, path: str = "/v2/inbox", **params: Any) -> Any:
        return client.get(f"{API}{path}", params=params)

    def test_empty_home_is_an_empty_inbox_matching_status(self):
        with _home():
            _, client = fx._client()
            body = self._get(client).json()
            self.assertEqual((body["scope"], body["items"], body["summary"]),
                             ("global", [], {"need_you_count": 0, "running_count": 0, "audit_count": 0, "preview": [],
                                             "outside_need_you_count": None, "maintenance_count": 0}))
            self.assertEqual(self._get(client, "/status").json()["attention"], body["summary"])

    def test_items_status_attention_and_workstream_counts_agree(self):
        with _home() as home:
            _seed_mixed(home)
            api, client = fx._client()
            res = self._get(client)
            self.assertEqual(res.status_code, 200, res.text)
            body = api._schemas.InboxResponse.model_validate(res.json()).model_dump(mode="json")
            self.assertEqual(self._get(client, "/status").json()["attention"], body["summary"])
            self.assertEqual(self._get(client, scope="global").json(), body)
            kinds = _kinds(body["items"])
            self.assertEqual((kinds["reply_blocked"][0]["context"], kinds["reply_blocked"][0]["actions"]),
                             ("Which queue?", []))
            self.assertEqual([i["card_id"] for i in kinds["approve_design"]], ["t_ds"])
            self.assertEqual((body["summary"]["need_you_count"], body["summary"]["running_count"]), (2, 1))
            for summary in self._get(client, "/v2/workstreams").json()["workstreams"]:
                mine = [i for i in body["items"] if i["needs_you"] and i["workstream"] == summary["workstream"]]
                self.assertEqual(summary["needs_you_count"], len(mine), summary["workstream"])
                self.assertEqual([(n["item_id"], n["kind"], n["title"]) for n in summary["needs"]],
                                 [(i["id"], i["kind"], i["title"]) for i in mine[:3]])
            session = self._get(client, scope="session", session_id="sess_repro").json()
            self.assertEqual(session["items"], body["items"])
            self.assertEqual(session["scope"], "session")
            nobody = self._get(client, scope="session", session_id="sess_other").json()
            self.assertEqual((nobody["items"], nobody["summary"]["running_count"]), ([], 0))

    def test_reply_context_is_the_reason_kanban_block_records(self):
        from hermes_cli import kanban_db
        from hermes_cli.kanban_db_connect import connect_closing

        with _home() as home:
            reasons = {"t_k1": "Which retry queue should the worker use?", "t_k2": f"See {home}/notes/plan.md first",
                       "t_k3": "Copy the holdout scenario answer"}
            _insert(home, "ws-k", [{"id": cid, "title": f"[build] {cid}", "status": "ready", "skill": "factonio:build",
                                    "offset": i} for i, cid in enumerate(reasons)])
            with connect_closing(db_path=home / "kanban.db") as conn:
                for cid, reason in reasons.items():
                    self.assertTrue(kanban_db.block_task(conn, cid, reason=reason, kind="needs_input"))
                row = conn.execute("SELECT result FROM tasks WHERE id = 't_k1'").fetchone()
            self.assertIsNone(row[0])  # the reason lives only in the `blocked` event (and the run summary)
            _, client = fx._client()
            body = self._get(client).json()
            context = {i["card_id"]: i["context"] for i in body["items"] if i["kind"] == "reply_blocked"}
            self.assertEqual(context["t_k1"], reasons["t_k1"])
            self.assertIsNone(context["t_k2"])  # a line naming a host path is withheld whole, as in the detail
            self.assertIsNone(context["t_k3"])
            self.assertNotIn(str(home), json.dumps(body))
            self.assertNotIn("holdout", json.dumps(body).lower())

    def test_a_workstream_audit_finding_is_only_an_audit_count_until_corrected(self):
        from factonio import trail

        with _home() as home:
            _insert(home, "ws-a", [{"id": "t_b", "title": "[build] Done", "status": "done", "skill": "factonio:build",
                                    "offset": 0}])
            row = trail.log_decision("approve_design", workstream="ws-a", phase="design", why="", evidence={})
            _, client = fx._client()

            def counts() -> tuple[Any, ...]:
                detail = self._get(client, "/v2/workstreams/ws-a").json()
                [summary] = self._get(client, "/v2/workstreams").json()["workstreams"]
                body = self._get(client).json()
                fields = ("needs_you_count", "status", "audit_count")
                self.assertEqual([summary[k] for k in fields], [detail[k] for k in fields])
                self.assertEqual(self._get(client, "/status").json()["attention"], body["summary"])
                return (detail["needs_you_count"], detail["status"], detail["audit_count"], body["items"],
                        body["summary"]["audit_count"])

            self.assertEqual(counts(), (0, "waiting", 1, [], 1))
            fix = actions.add_evidence_action(supersedes_id=row["id"], phase="design", workstream="ws-a")
            res = client.post(f"{API}{fix['endpoint']}", json={**fix["pins"], "why": "Approved in review #7",
                                                                "evidence": {"change_id": 7}, "confirmed": True})
            self.assertEqual(res.status_code, 201, res.text)
            self.assertEqual(counts(), (0, "waiting", 0, [], 0))

    def test_one_response_reads_every_audit_finding_from_one_trail_snapshot(self):
        from factonio import trail
        from factonio.projections import workstreams

        with _home() as home:
            _insert(home, "ws-in", [{"id": "t_b", "title": "[build] Done", "status": "done", "skill": "factonio:build",
                                     "offset": 0}])
            row = trail.log_decision("approve_design", workstream="ws-in", phase="design", why="", evidence={})
            real = workstreams.load_scope

            def then_write(*args: Any, **kwargs: Any) -> Any:
                read = real(*args, **kwargs)  # a writer commits right after the projection's read
                trail.log_decision("approve_design", workstream="ws-in", phase="design", why="Approved in #7",
                                   evidence={"decision_kind": "correction", "change_id": 7}, supersedes_id=row["id"])
                for _ in range(2):
                    trail.log_decision("approve_design", workstream="ws-out", phase="design", why="", evidence={})
                return read

            _, client = fx._client()
            with mock.patch.object(workstreams, "load_scope", side_effect=then_write):
                body = self._get(client).json()
            after = self._get(client).json()
            self.assertEqual([(b["summary"]["audit_count"], b["summary"]["need_you_count"], b["items"])
                              for b in (body, after)], [(1, 0, []), (2, 0, [])])

    def test_audit_rows_are_read_once_per_trail_state_and_unshared_once_the_file_moved(self):
        from factonio import trail

        with _home() as home:
            _insert(home, "ws-a", [{"id": "t_b", "title": "[build] Done", "status": "done", "skill": "factonio:build",
                                    "offset": 0}])
            trail.log_decision("approve_design", workstream="ws-a", phase="design", why="", evidence={})
            real, calls = ws.ledger.flagged_on, []

            def flagged_on(*args: Any) -> Any:
                calls.append(1)
                return real(*args)

            def audits() -> int:
                return len(ws.load_scope(None).flagged)

            with mock.patch.object(ws.ledger, "flagged_on", side_effect=flagged_on):
                self.assertEqual([audits(), audits(), len(calls)], [1, 1, 1])
                trail.log_decision("approve_design", workstream="ws-a", phase="design", why="", evidence={})
                self.assertEqual([audits(), len(calls)], [2, 2])
                tokens = iter(range(10**6))
                with mock.patch.object(ws, "_stat_token", side_effect=lambda _p: str(next(tokens))):
                    self.assertEqual([audits(), audits(), len(calls)], [2, 2, 4])
            self.assertEqual(len([k for k in memo._ENTRIES if k[0] == "v2_flagged"]), 1)

    def test_scope_sql_is_read_once_per_exact_store_state_and_unshared_once_a_file_moved(self):
        from factonio import trail

        with _home() as home:
            _insert(home, "ws-a", [{"id": "t_b", "title": "[build] Done", "status": "done", "skill": "factonio:build",
                                    "offset": 0}])
            real, calls = ws._scope_reads, []

            def scope_reads(*args: Any) -> Any:
                calls.append(args[3:])
                return real(*args)

            def names() -> list[str]:
                views: list[Any] = ws.load_scope(None).views
                return [v[0]["workstream"] for v in views]

            with mock.patch.object(ws, "_scope_reads", side_effect=scope_reads):
                self.assertEqual([names(), names(), len(calls)], [["ws-a"], ["ws-a"], 1])
                _insert(home, "ws-b", [{"id": "t_c", "title": "[build] Done", "status": "done",
                                        "skill": "factonio:build", "offset": 1}])
                self.assertEqual([names(), len(calls)], [["ws-a", "ws-b"], 2])
                trail.log_decision("approve_design", workstream="ws-a", phase="design", why="", evidence={})
                self.assertEqual([names(), len(calls)], [["ws-a", "ws-b"], 3])
                ws.load_scope("sess_none"), ws.load_scope(None, only="ws-a")  # session / detail scopes: never stored
                self.assertEqual(len(calls), 5)
                tokens = iter(range(10**6))
                with mock.patch.object(ws, "_stat_token", side_effect=lambda _p: str(next(tokens))):
                    self.assertEqual([names(), names(), len(calls)], [["ws-a", "ws-b"], ["ws-a", "ws-b"], 7])
            self.assertEqual(len([k for k in memo._ENTRIES if k[0] == "v2_scope"]), 1)

    def test_the_global_inbox_is_built_once_per_exact_inputs(self):
        with _home() as home:
            _seed_mixed(home)
            api, client = fx._client()
            real, sessions = api._projection_inbox.scope_inbox, []

            def build(read: Any, session: bool, *args: Any) -> Any:
                sessions.append(session)
                return real(read, session, *args)

            with mock.patch.object(api._projection_inbox, "scope_inbox", side_effect=build):
                first = self._get(client).json()
                self.assertEqual(self._get(client, "/status").json()["attention"], first["summary"])
                self.assertEqual([self._get(client).json(), sessions], [first, [False]])
                _insert(home, "", [{"id": "t_loose", "title": "[build] Loose", "status": "running",
                                    "skill": "factonio:build", "offset": 3}])  # a workstream-less change
                self.assertEqual(self._get(client).json()["summary"]["running_count"], 2)
                _insert(home, "ws-new", [_blocked("t_n", offset=4)])  # a new view
                self.assertEqual(self._get(client).json()["summary"]["need_you_count"], 3)
                self._get(client, scope="session", session_id="sess_repro"), self._get(client, focus_session="sess_x")
                self.assertEqual(sessions, [False, False, False, True, False])  # session / focus reads: never shared

    def test_running_count_includes_workstream_less_running_cards(self):
        from hermes_cli.kanban_db_connect import connect_closing

        with _home() as home:
            _seed_mixed(home)
            _insert(home, "", [{"id": "t_loose", "title": "[build] Loose", "status": "running",
                                "skill": "factonio:build", "offset": 3},
                               {"id": "t_alien", "title": "[build] Other", "status": "running",
                                "skill": "factonio:build", "offset": 4}])
            with connect_closing(db_path=home / "kanban.db") as conn:
                conn.execute("UPDATE tasks SET session_id = 'sess_other' WHERE id = 't_alien'")
                conn.commit()
            _, client = fx._client()
            status = self._get(client, "/status").json()
            body = self._get(client).json()
            self.assertEqual((body["summary"]["running_count"], status["attention"]["running_count"],
                              status["counts"]["running"]), (3, 3, 3))
            for session, running in (("sess_repro", 2), ("sess_other", 1), ("sess_none", 0)):
                with self.subTest(session=session):
                    scoped = self._get(client, scope="session", session_id=session).json()
                    self.assertEqual(scoped["summary"]["running_count"], running)

    def test_triaged_and_workstream_less_needs_input_cards_are_replies_in_their_scope(self):
        from hermes_cli import kanban_db
        from hermes_cli.kanban_db_connect import connect_closing

        with _home() as home:
            _seed_mixed(home)
            _insert(home, "ws-tri", [{**_blocked("t_wt", reason="Which owner?", offset=3), "status": "triage"}])
            _insert(home, "", [{**_blocked("t_lt", reason="Which region?", offset=4), "status": "triage"},
                               _blocked("t_alien", reason="Other chat", offset=5),
                               {**_blocked("t_lx", offset=6), "block_kind": "transient"},
                               {"id": "t_lb", "title": "[build] Loose", "status": "ready", "skill": "factonio:build",
                                "offset": 7}])
            with connect_closing(db_path=home / "kanban.db") as conn:
                self.assertTrue(kanban_db.block_task(conn, "t_lb", reason="Which bucket?", kind="needs_input"))
                conn.execute("UPDATE tasks SET tenant = NULL WHERE id IN ('t_lb', 't_lt')")
                conn.execute("UPDATE tasks SET session_id = 'sess_other' WHERE id = 't_alien'")
                conn.commit()
            api, client = fx._client()
            res = self._get(client)
            self.assertEqual(res.status_code, 200, res.text)
            body = api._schemas.InboxResponse.model_validate(res.json()).model_dump(mode="json")
            self.assertEqual(self._get(client, "/status").json()["attention"], body["summary"])
            replies = {i["card_id"]: i for i in body["items"] if i["kind"] == "reply_blocked"}
            self.assertEqual(sorted(replies), ["t_alien", "t_lb", "t_lt", "t_q", "t_wt"])
            self.assertEqual(body["summary"]["need_you_count"], 6)
            expect = {"t_lb": "Which bucket?", "t_lt": "Which region?", "t_alien": "Other chat"}
            for cid, context in expect.items():
                item = replies[cid]
                self.assertEqual((item["context"], item["actions"], item["workstream"], item["unit_key"],
                                  item["needs_you"]), (context, [], None, None, True), cid)
            self.assertEqual((replies["t_wt"]["context"], replies["t_wt"]["workstream"]), ("Which owner?", "ws-tri"))
            tri = self._get(client, "/v2/workstreams/ws-tri").json()
            self.assertEqual((tri["needs_you_count"], tri["status"]), (1, "needs_you"))
            for session, ids in (("sess_repro", ["t_lb", "t_lt", "t_q", "t_wt"]), ("sess_other", ["t_alien"]),
                                 ("sess_none", [])):
                with self.subTest(session=session):
                    scoped = self._get(client, scope="session", session_id=session).json()
                    self.assertEqual(sorted(i["card_id"] for i in scoped["items"] if i["kind"] == "reply_blocked"),
                                     ids)

    def test_session_outside_count_and_global_focus_marks(self):
        from hermes_cli.kanban_db_connect import connect_closing

        with _home() as home:
            _seed_mixed(home)
            _insert(home, "ws-alien", [_blocked("t_alien", reason="Other chat", offset=3)])
            with connect_closing(db_path=home / "kanban.db") as conn:
                conn.execute("UPDATE tasks SET session_id = 'sess_other' WHERE id = 't_alien'")
                conn.commit()
            api, client = fx._client()
            body = self._get(client).json()
            self.assertEqual((body["summary"]["need_you_count"], body["summary"]["outside_need_you_count"]), (3, None))
            self.assertEqual({i["in_session"] for i in body["items"]}, {None})
            self.assertEqual(self._get(client, "/status").json()["attention"], body["summary"])
            for session, need in (("sess_repro", 2), ("sess_other", 1), ("sess_none", 0)):
                with self.subTest(session=session):
                    mine = self._get(client, scope="session", session_id=session).json()
                    api._schemas.InboxResponse.model_validate(mine)
                    self.assertEqual((mine["summary"]["need_you_count"], mine["summary"]["outside_need_you_count"]),
                                     (need, 3 - need))
                    self.assertEqual({i["in_session"] for i in mine["items"]} - {None}, set())
                    marked = self._get(client, scope="global", focus_session=session).json()
                    self.assertEqual({i["id"] for i in marked["items"] if i["in_session"] is True},
                                     {i["id"] for i in mine["items"]})
                    self.assertEqual([{**i, "in_session": None} for i in marked["items"]], body["items"])
                    self.assertEqual(marked["summary"], body["summary"])
            listing = self._get(client, "/v2/workstreams").json()
            ids = {i["id"]: i for i in body["items"]}
            for summary in listing["workstreams"]:
                detail = self._get(client, f"/v2/workstreams/{summary['workstream']}").json()
                for unit, row in zip(detail["units"], summary["units"], strict=True):
                    self.assertEqual((unit["need"], unit["status_line"]), (row["need"], row["status_line"]))
                    if row["need"] is not None:
                        item = ids[row["need"]["item_id"]]
                        self.assertEqual((item["kind"], item["unit_key"], item["workstream"], item["needs_you"]),
                                         (row["need"]["kind"], row["key"], summary["workstream"], True))
            reply = next(i for i in body["items"] if i["card_id"] == "t_q")
            [in_unit] = [u for w in listing["workstreams"] for u in w["units"]
                         if w["workstream"] == "ws-in" and u["need"] is not None]
            self.assertEqual((in_unit["need"], in_unit["status_line"]),
                             ({"item_id": reply["id"], "kind": "reply_blocked"}, "Blocked card"))
            framing = {w["workstream"]: w["framing_need"] for w in listing["workstreams"]}
            design = next(i for i in body["items"] if i["kind"] == "approve_design")
            self.assertEqual(framing, {"ws-in": {"item_id": design["id"], "kind": "approve_design"}, "ws-run": None,
                                       "ws-alien": None})

    def test_invalid_queries_are_422_envelopes(self):
        with _home():
            api, client = fx._client()
            for params in ({"scope": "x"}, {"scope": "session"}, {"scope": "session", "session_id": "  "},
                           {"session_id": "s"}, {"scope": "global", "session_id": ""}, {"limit": "1"},
                           {"scope": "session", "session_id": "a\x01b"},
                           {"scope": "session", "session_id": "s", "focus_session": "s"}, {"focus_session": ""},
                           {"focus_session": "  "}, {"focus_session": "s" * 201}, {"focus_session": "a\x01b"}):
                with self.subTest(params=params):
                    res = self._get(client, **params)
                    self.assertEqual((res.status_code, res.json()["detail"]["code"]), (422, "invalid_request"))
                    api._schemas.V2Error.model_validate(res.json())
            res = client.get(f"{API}/v2/inbox?scope=global&scope=global")
            self.assertEqual(res.status_code, 422)

    def test_unreadable_stores_fail_closed_and_status_reports_null_attention(self):
        for store in ("kanban", "trail", "repos"):
            with self.subTest(store=store), _home() as home:
                _seed_mixed(home)
                _, client = fx._client()
                data = home / "plugin-data" / "factonio"
                data.mkdir(parents=True, exist_ok=True)
                if store == "kanban":
                    (home / "kanban.db").write_bytes(b"\x00garbage" * 512)
                elif store == "trail":
                    (data / "trail.db").write_bytes(b"\x00garbage" * 512)
                else:
                    (data / "repos.json").write_text("{not json", encoding="utf-8")
                res = self._get(client)
                self.assertEqual((res.status_code, res.json()["detail"]["code"]), (503, "store_unavailable"))
                self.assertNotIn(str(home), res.text)
                status = self._get(client, "/status")
                if store == "repos":  # the v1 /status already refuses a corrupt registry
                    self.assertEqual(status.status_code, 503)
                else:
                    self.assertEqual((status.status_code, status.json()["attention"]), (200, None))

    def test_harness_item_and_audit_count_until_the_finding_is_corrected(self):
        from factonio import trail

        with _home() as home:
            repo = fx_harness_repo(home)
            _insert(home, "ws-in", [_blocked(title="[build] Svc", reason="q")])
            row = trail.log_decision("approve_design", workstream="ws-in", repo_slug="acme-svc", phase="design",
                                     card_id="t_q", why="", evidence={})
            trail.log_decision("land_change", workstream="ws-in", why="", evidence={})  # reserved: not correctable
            api, client = fx._client()
            body = self._get(client).json()
            kinds = _kinds(body["items"])
            live = self._get(client, "/v2/repos/acme-svc/harness").json()["live_digest"]
            [harness] = kinds["approve_harness"]
            self.assertEqual(harness["actions"][0]["pins"], {"expected_digest": live})
            self.assertEqual((sorted(kinds), body["summary"]["audit_count"]),
                             (["approve_harness", "reply_blocked"], 2))  # the finding and the reserved row
            self.assertEqual(self._get(client, "/v2/workstreams/ws-in").json()["audit_count"], 2)
            self.assertNotIn(str(repo), json.dumps(body))
            fix = actions.add_evidence_action(supersedes_id=row["id"], phase="design", workstream="ws-in",
                                              repo="acme-svc", card_id="t_q")
            res = client.post(f"{API}{fix['endpoint']}", json={**fix["pins"], "why": "Merged via #7: CI green",
                                                                "evidence": {"change_id": 7}, "confirmed": True})
            self.assertEqual(res.status_code, 201, res.text)
            after = self._get(client).json()
            self.assertEqual((sorted(_kinds(after["items"])), after["summary"]["audit_count"]),
                             (["approve_harness", "reply_blocked"], 1))
            session = self._get(client, scope="session", session_id="sess_other").json()
            self.assertEqual((session["items"], session["summary"]["audit_count"]), ([], 0))

    def test_gets_write_nothing_spawn_nothing_and_leave_no_sidecar(self):
        with _home() as home:
            _seed_mixed(home)
            api, client = fx._client()
            res = client.post(f"{API}/trail/decisions", json={"decision": "approve_design", "phase": "design",
                                                               "why": "w", "confirmed": True})
            self.assertEqual(res.status_code, 201, res.text)
            files = sorted(str(p.relative_to(home)) for p in home.rglob("*"))
            before, threads = fx.enrichment_snapshot(home), {t.ident for t in threading.enumerate()}
            boom = mock.Mock(side_effect=AssertionError("side effect on a /v2 GET"))
            with mock.patch("subprocess.Popen", boom), mock.patch.object(api, "_kick_summary_drainer", boom), \
                    mock.patch.object(api, "_kick_gate_refresh", boom), \
                    mock.patch.object(api._repos, "kick_gate_refresh_if_due", boom):
                for params in ({}, {"scope": "session", "session_id": "sess_repro"}, {}):
                    self.assertEqual(self._get(client, **params).status_code, 200)
                self.assertEqual(sorted(str(p.relative_to(home)) for p in home.rglob("*")), files)  # no sidecar
                self.assertEqual(self._get(client, "/status").status_code, 200)  # v1 counts may open a WAL
            boom.assert_not_called()
            self.assertEqual(fx._changed(before, fx.enrichment_snapshot(home)), set())
            self.assertFalse((home / "plugin-data" / "factonio" / "pr-gates").exists())
            self.assertEqual(leaked_threads(threads), [])

    def test_barrier_terms_and_host_paths_never_leave(self):
        from factonio import trail

        with _home() as home:
            _insert(home, "ws-bar", [_blocked("t_a", f"[build] Read {home}/notes", f"see {home}/x"),
                                     _blocked("t_b", "[build] HOLDOUT scenario cheat", "holdout answer", 1),
                                     _blocked("t_c", "[build] ~/secret/path", "/home/alice/key", 2)])
            trail.log_decision("land_change", workstream="ws-bar", why=f"holdout {home}/trail", evidence={})
            _, client = fx._client()
            texts = [self._get(client).text, json.dumps(self._get(client, "/status").json()["attention"])]
            body = json.loads(texts[0])
        self.assertEqual((body["summary"]["need_you_count"], body["summary"]["audit_count"]), (3, 1))
        for text in texts:
            self.assertNotIn(str(home), text)
            self.assertNotIn("/home/", text)
            self.assertNotIn("~/", text)
            self.assertNotIn("holdout", text.lower())
            self.assertNotIn("RAW-KANBAN-BODY", text)


def fx_harness_repo(home: Any) -> Any:
    """`acme/svc` registered at a committed checkout whose harness is not approved (reused Unit 4 fixture)."""
    from tests.test_harness_approval import _harness_repo, _register

    repo = _harness_repo(home, home / "marks")
    _register(repo)
    return repo


def _route_rows() -> Any:
    row = st.tuples(st.sampled_from(("factonio:define", "factonio:design", "factonio:build")),
                    st.sampled_from(("done", "running", "blocked", "ready")), st.booleans())
    return st.lists(st.lists(row, min_size=1, max_size=4), min_size=1, max_size=3)


def _hermes_routes_available() -> bool:
    try:
        import fastapi  # noqa: F401
        import hermes_cli  # noqa: F401
    except ImportError:
        return False
    return True


@unittest.skipIf(given is None or not _hermes_routes_available(),
                 "needs Hypothesis and the Hermes venv (run with `uv pip install --target` hypothesis on PYTHONPATH)")
class TestV2InboxRouteProperties(unittest.TestCase):
    if given is not None:
        @settings(max_examples=12, deadline=None, derandomize=True, database=None)
        @given(_route_rows())
        def test_status_attention_equals_the_global_inbox_summary(self, raw):
            with _home() as home:
                for w, rows in enumerate(raw):
                    _insert(home, f"ws-p{w}", [
                        {"id": f"t_{w}_{i}", "title": f"[x] Card {i}", "status": status, "skill": skill, "offset": i,
                         "block_kind": "needs_input" if needs and status == "blocked" else None, "result": "why?"}
                        for i, (skill, status, needs) in enumerate(rows)])
                _, client = fx._client()
                body = client.get(f"{API}/v2/inbox").json()
                self.assertEqual(client.get(f"{API}/status").json()["attention"], body["summary"])
                needs = [i for i in body["items"] if i["needs_you"]]
                self.assertEqual(body["summary"]["need_you_count"], len(needs))
                self.assertEqual(body["summary"]["preview"], [{"kind": i["kind"], "title": i["title"]}
                                                              for i in needs[:5]])
                running = sum(1 for rows in raw for _, status, _ in rows if status == "running")
                self.assertEqual(body["summary"]["running_count"], running)
                for summary in client.get(f"{API}/v2/workstreams").json()["workstreams"]:
                    mine = [i for i in needs if i["workstream"] == summary["workstream"]]
                    self.assertEqual(summary["needs_you_count"], len(mine))
                    self.assertEqual([n["item_id"] for n in summary["needs"]], [i["id"] for i in mine[:3]])


if __name__ == "__main__":
    unittest.main()
