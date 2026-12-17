"""`/v2` workstream read model: the pure 5-state / title / vendor / timer / action core of
`projections/workstreams.py` and the read-only `GET /v2/workstreams` / `GET /v2/workstreams/{workstream}` routes
(keyset paging, list/detail agreement, 404 / 422 / 503 envelopes, barrier and host-path scrubbing, memo).

The Hypothesis properties run where Hypothesis is installed (`tests/property_tests.py` imports them for the required
`property-tests` hook); everything else needs only the Hermes venv."""

from __future__ import annotations

import atexit
import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from typing import Any, Iterator, Optional
from unittest import mock

from tests._env import PLUGIN_ROOT, init_trail_store, isolated_hermes_home, leaked_threads

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.metrics.workstream_summary import change_lifecycle  # noqa: E402
from factonio.projections import framing, inbox, memo  # noqa: E402
from factonio.projections import workstreams as ws  # noqa: E402
from factonio.projections import workstream_units as wu  # noqa: E402

try:
    from hypothesis import configuration, given, settings
    from hypothesis import strategies as st
except ImportError:  # the Hermes venv has no Hypothesis; the `property-tests` hook runs these
    given = settings = st = None  # type: ignore[assignment]  # placeholders, every use is skipped below
else:
    _HYPOTHESIS_HOME = tempfile.mkdtemp(prefix="factonio-hypothesis-")  # never a `.hypothesis/` in the checkout
    atexit.register(shutil.rmtree, _HYPOTHESIS_HOME, True)
    configuration.set_hypothesis_home_dir(_HYPOTHESIS_HOME)

API = "/api/plugins/factonio"
SHA = "a" * 40
OTHER_SHA = "b" * 40
T0 = 1_790_000_000.0


def _card(cid: str, phase: str, status: str, at: float, **kw: Any) -> dict[str, Any]:
    card = {"id": cid, "title": f"[{phase}] {cid}", "phase": phase, "status": status, "workstream": "ws-a",
            "parents": [], "pr": None, "local_target": None, "verdict": None, "panel_id": None, "panel_vendor": None,
            "vendor": None, "model": None, "block_kind": None, "unit": None, "created_at": at, "started_at": at,
            "completed_at": at + 5 if status == "done" else None}
    card.update(kw)
    return card


def _pr(number: int = 7, head: Optional[str] = SHA) -> dict[str, Any]:
    return {"repo": "acme/api", "number": number, "head_sha": head}


def _gate(head: str = SHA, *, at: str = "2027-01-01T00:00:00+00:00", ok: bool = True, ready: bool = True,
          check: str = "pass", repo: str = "acme/api") -> dict[str, Any]:
    return {"forge": "github", "change_id": 7, "repo": repo, "repo_slug": repo.replace("/", "-"), "ok": ok,
            "head_sha": head,
            "checked_at": at, "state": "open", "ready_to_merge": ready, "ci": {"checks": [{"name": "ci", "status": check}]},
            "reviews": {"clear_confirmed": True}, "branch": {"mergeable": True}}


OPEN = {"change_gates": [_gate()]}  # a stored Merge Gate snapshot confirming Change #7 open


def _verified_pr_unit(**verify: Any) -> list[dict[str, Any]]:
    return [_card("t_b1", "build", "done", T0, pr=_pr()),
            _card("t_vc", "verify-code", "done", T0 + 10, pr=_pr(), parents=["t_b1"], verdict="pass", **verify),
            _card("t_vb", "verify-behavior", "done", T0 + 11, pr=_pr(), parents=["t_b1"], verdict="pass")]


PANEL = "vp_0123abcdef"


def _target(**over: Any) -> dict[str, Any]:
    """One `WorkstreamFacts.gate_targets` row (`metrics.open_gate_targets`)."""
    return {"forge": "github", "repo": "acme/api", "repo_slug": "acme-api", "change_id": 7, "head_sha": SHA,
            "merged": False, **over}


def _facts(cards: list[dict[str, Any]], **kw: Any) -> ws.WorkstreamFacts:
    meta = {"merged_prs": [], "change_gates": [], "governing_trail": [], "max_retries": 3, "repo": "acme/api",
            **kw.pop("meta", {})}
    return ws.WorkstreamFacts("ws-a", cards, meta, **{"merge_method": "squash", "registered_repo": "acme-api", **kw})


def _kinds(unit: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {a["kind"]: a for a in unit["actions"]}


def _schemas() -> Any:
    from dashboard import plugin_api

    return plugin_api._schemas


# --- pure core --------------------------------------------------------------------------------------------------


class TestTitlesVendorsTimers(unittest.TestCase):
    def test_title_precedence_and_whole_long_titles(self):
        define = [_card("t_d", "define", "done", T0, title="[define] [ui] Faster webhook retries for every tenant")]
        self.assertEqual(ws.workstream_title("ws-a", "Named by summary", "Why line\nmore", define), "Named by summary")
        self.assertEqual(ws.workstream_title("ws-a", None, "  Start reason line  \nsecond", define), "Start reason line")
        self.assertEqual(ws.workstream_title("ws-a", None, None, define), "Faster webhook retries for every tenant")
        self.assertEqual(ws.workstream_title("ws-a", None, None, []), "ws-a")
        for tainted in ("Hold-Out scenario names", "Fix /home/alice/.hermes/x", " ", 7):
            with self.subTest(tainted=tainted):
                self.assertEqual(ws.workstream_title("ws-a", tainted, None, define),
                                 "Faster webhook retries for every tenant")
        long = "x" * 230
        self.assertEqual(ws.workstream_title("ws-a", long, None, []), "x" * 199 + "…")
        self.assertEqual(ws.workstream_title("ws-a", "y" * 200, None, []), "y" * 200)

    def test_served_unit_titles_drop_every_leading_tag(self):
        from factonio.metrics.workstream_summary import workstream_projection

        for title, served in (("[build] [build] Unit 8: X", "Unit 8: X"), (" [BUILD]\t[ui][build]Unit 9", "Unit 9"),
                              ("[build] Keep [this] tag", "Keep [this] tag"), ("Untagged", "Untagged"), (None, "")):
            with self.subTest(title=title):
                card = _card("t_b1", "build", "done", T0, pr=_pr(), title=title)
                self.assertEqual(workstream_projection("ws-a", [card], {}, None)[1][0]["title"], served)
                self.assertEqual(ws.project_workstream(_facts([card]))["units"][0]["title"], served or "pr:acme/api#7")

    def test_vendor_and_model_short_are_server_derived(self):
        card = _card("t", "build", "done", T0, vendor="anthropic", model="openrouter/anthropic/claude-opus-5")
        self.assertEqual(ws.vendor_of(card), {"vendor": "anthropic", "model_short": "claude-opus-5"})
        self.assertEqual(ws.vendor_of(_card("t", "build", "done", T0)), {"vendor": None, "model_short": None})

    def test_current_attempt_is_integer_and_anchors_only_a_running_cards_open_run(self):
        runs = [(T0, T0 + 10.9), (T0 + 20, T0 + 25), (T0 + 30, None)]
        self.assertEqual(ws.current_attempt(runs, "running"), (int((T0 + 30) * 1000), None))
        self.assertEqual(ws.current_attempt(runs[:2], "done"), (int((T0 + 20) * 1000), int((T0 + 25) * 1000)))
        self.assertEqual(ws.current_attempt(runs, "done"), (None, None))
        self.assertEqual(ws.current_attempt([], "running"), (None, None))
        self.assertEqual(ws.current_attempt([(None, None), ("x", 1), (True, None)], "running"), (None, None))
        self.assertEqual(ws.current_attempt([(T0, T0 - 5)], "done"), (None, None))
        card = _card("t_b1", "build", "running", T0, completed_at=None)
        detail = ws.project_workstream(_facts([card], attempts=ws.card_attempts([card], {"t_b1": runs})))
        unit = detail["units"][0]
        self.assertEqual((unit["active_seconds"], unit["anchor_epoch_ms"]), (0, int((T0 + 30) * 1000)))
        self.assertEqual(unit["rounds"][0]["cards"][0]["anchor_epoch_ms"], int((T0 + 30) * 1000))
        self.assertEqual(detail["status"], "in_progress")


class TestStatusAndActions(unittest.TestCase):
    def test_land_ready_unit_needs_you_with_a_pinned_land_action(self):
        detail = ws.project_workstream(_facts(_verified_pr_unit(), meta={"change_gates": [_gate()]}))
        unit = detail["units"][0]
        self.assertEqual((detail["status"], detail["needs_you_count"], unit["state"]), ("needs_you", 1, "done"))
        land = _kinds(unit)["land_change"]
        self.assertEqual((land["enabled"], land["disabled_reason"], land["endpoint"]), (True, None, "/land-change"))
        self.assertEqual(land["pins"], {"repo": "acme-api", "change_id": 7, "expected_head_sha": SHA,
                                        "method": "squash", "workstream": "ws-a"})
        self.assertEqual(unit["spine"], ["pass", "pending", "pass", "pending"])  # green but unmerged: never pass
        self.assertEqual((unit["merge_gate"]["state"], unit["merge_gate"]["ready_to_land"]), ("pending", True))
        self.assertEqual((unit["merge_state"], unit["badge"], unit["tone"], unit["activity"]),
                         ("ready", "Ready to merge", "info", "waiting"))
        self.assertEqual(unit["change"], {"forge": None, "change_id": 7, "url": None, "head_sha": SHA, "state": "open",
                                          "merged_ms": None})

    def test_land_is_disabled_with_a_reason_unless_every_condition_holds(self):
        cases = {
            "auto policy": ({"change_gates": [_gate()]}, {"merge_policy": "auto"}, "merge_policy is auto"),
            "no snapshot": ({}, {}, "No Merge Gate snapshot"),
            "red gate": ({"change_gates": [_gate(ready=False)]}, {}, "not green"),
            "other head": ({"change_gates": [_gate(OTHER_SHA)]}, {}, "not ready to land (Waiting on CI)"),
            "failing CI": ({"change_gates": [_gate(check="fail")]}, {}, "not ready to land (Blocked)"),
        }
        for name, (meta, extra, reason) in cases.items():
            with self.subTest(name):
                detail = ws.project_workstream(_facts(_verified_pr_unit(), meta=meta, **extra))
                land = _kinds(detail["units"][0])["land_change"]
                self.assertFalse(land["enabled"])
                self.assertIn(reason, land["disabled_reason"])
                self.assertNotEqual(detail["status"], "needs_you")
        no_method = ws.project_workstream(_facts(_verified_pr_unit(), merge_method=None))
        self.assertNotIn("land_change", _kinds(no_method["units"][0]))

    def test_rejection_countersign_and_retry_reason(self):
        cards = _verified_pr_unit()
        cards[1].update(verdict="reject")
        unconfirmed = ws.project_workstream(_facts(cards))  # no stored Change state: never needs you
        self.assertEqual((unconfirmed["status"], unconfirmed["needs_you_count"]), ("attention", 0))
        detail = ws.project_workstream(_facts(cards, meta=OPEN))
        unit = detail["units"][0]
        self.assertEqual((unit["state"], unit["badge"], detail["status"], detail["needs_you_count"]),
                         ("attention", "Rejected", "needs_you", 1))
        sign = _kinds(unit)["countersign"]
        self.assertTrue(sign["enabled"])
        self.assertEqual(sign["pins"], {"repo": "acme-api", "change_id": 7, "expected_head_sha": SHA,
                                        "verify_card_ids": ["t_vc"], "workstream": "ws-a"})
        retry = [*cards, _card("t_b2", "build", "running", T0 + 30, pr=_pr(), completed_at=None)]
        detail = ws.project_workstream(_facts(retry))
        sign = _kinds(detail["units"][0])["countersign"]
        self.assertEqual((sign["enabled"], sign["disabled_reason"]), (False, "Retry 2 of 4 is running"))
        self.assertEqual((detail["status"], detail["needs_you_count"]), ("in_progress", 0))
        self.assertEqual(ws.retry_reason(3, None), "Retry 3 is running")

    def test_countersigned_unit_offers_revoke(self):
        cards = _verified_pr_unit()
        cards[1].update(verdict="reject")
        row = {"id": "d_cs1", "decision": "countersign_rejection", "ts": "2026-09-21T12:00:00+00:00",
               "result": "countersigned", "is_superseded": False, "actor": "human",
               "evidence": {"repo": "acme/api", "change_id": 7, "head_sha": SHA, "verify_card_ids": ["t_vc"]}}
        detail = ws.project_workstream(_facts(cards, meta={"governing_trail": [row]}))
        unit = detail["units"][0]
        self.assertEqual((unit["state"], unit["countersign"]), ("countersigned", {"id": "d_cs1", "panel_id": None}))
        revoke = _kinds(unit)["revoke_countersign"]
        self.assertEqual(revoke["pins"], {"repo": "acme-api", "change_id": 7, "revoke": "d_cs1"})

    def test_countersign_and_revoke_need_a_registered_repository(self):
        cards = _verified_pr_unit()
        cards[1].update(verdict="reject")
        row = {"id": "d_cs1", "decision": "countersign_rejection", "ts": "2026-09-21T12:00:00+00:00",
               "result": "countersigned", "is_superseded": False, "actor": "human",
               "evidence": {"repo": "acme/api", "change_id": 7, "head_sha": SHA, "verify_card_ids": ["t_vc"]}}
        for name, extra in {"unregistered": {"registered_repo": None},
                            "other repo": {"meta": {"repo": "zeta/web"}}}.items():
            with self.subTest(name):
                detail = ws.project_workstream(_facts(cards, **extra))
                self.assertNotIn("countersign", _kinds(detail["units"][0]))
                self.assertEqual((detail["status"], detail["needs_you_count"]), ("attention", 0))
                signed = _facts(cards, **{**extra, "meta": {**extra.get("meta", {}), "governing_trail": [row]}})
                self.assertNotIn("revoke_countersign", _kinds(ws.project_workstream(signed)["units"][0]))
        other = ws.project_workstream(_facts(cards, meta={"repo": "zeta/web"}, repo_policies={"acme/api": (
            "ask", "squash", "acme-registered")}))
        self.assertEqual(_kinds(other["units"][0])["countersign"]["pins"]["repo"], "acme-registered")

    def test_an_open_audit_finding_never_needs_you_and_is_served_as_audit_count(self):
        audit = [{"id": "d_1", "workstream": "ws-a"}, {"id": "d_2", "workstream": "ws-a"}]
        merged = {"merged_prs": [{"repo": "acme/api", "number": 7}], "closed": True}  # closure: planned count reached
        for cards, meta in (([_card("t_b", "build", "done", T0, pr=_pr())], {}), (_verified_pr_unit(), merged)):
            clean = ws.project_workstream(_facts(cards, meta=meta))
            detail = ws.project_workstream(_facts(cards, meta=meta, audit=audit))
            self.assertEqual((detail["status"], detail["needs_you_count"], detail["audit_count"]),
                             (clean["status"], 0, 2))
            self.assertEqual(ws.summary_of(detail, [])["audit_count"], 2)
            _schemas().WorkstreamDetailResponse.model_validate(detail)
            _schemas().WorkstreamSummaryV2.model_validate(ws.summary_of(detail, []))
        self.assertEqual((clean["status"], clean["audit_count"]), ("done", 0))  # a finding never moves it out of done

    def test_publish_reply_design_and_merged_units(self):
        local = {"repo": "acme/api", "branch": "feat-x", "head_sha": SHA, "base_branch": "main"}
        cards = [_card("t_b1", "build", "done", T0, local_target=local),
                 _card("t_vc", "verify-code", "done", T0 + 1, local_target=local, parents=["t_b1"], verdict="pass"),
                 _card("t_vb", "verify-behavior", "done", T0 + 2, local_target=local, parents=["t_b1"],
                       verdict="pass")]
        detail = ws.project_workstream(_facts(cards))
        publish = _kinds(detail["units"][0])["publish_change"]
        self.assertEqual((detail["status"], detail["units"][0]["state"]), ("needs_you", "human"))
        self.assertEqual(publish["pins"], {"repo": "acme/api", "branch": "feat-x", "expected_head_sha": SHA,
                                           "title": "t_b1", "workstream": "ws-a", "card_id": "t_b1"})
        self.assertEqual(detail["units"][0]["change"]["forge"], "local")

        blocked = [_card("t_b1", "build", "blocked", T0, block_kind="needs_input", pr=_pr())]
        self.assertEqual(ws.project_workstream(_facts(blocked))["status"], "needs_you")

        design = [_card("t_ds", "design", "done", T0)]
        detail = ws.project_workstream(_facts(design))
        self.assertEqual([a["kind"] for a in detail["actions"]], ["approve_design", "request_design_revision"])
        self.assertEqual((detail["status"], detail["needs_you_count"]), ("needs_you", 1))

        landed = {"merged_prs": [{"repo": "acme/api", "number": 7}]}
        merged = ws.project_workstream(_facts(_verified_pr_unit(), meta={**landed, "closed": True}))
        unit = merged["units"][0]
        self.assertEqual((merged["status"], merged["status_reason"], unit["state"], unit["actions"], unit["spine"][-1],
                          merged["done_units"]), ("done", None, "merged", [], "pass", 1))
        # Every unit merged but the closure is open (planned count not reached or unknown): waiting, between units.
        between = ws.project_workstream(_facts(_verified_pr_unit(), meta={**landed, "waiting_reason": "between_units"}))
        self.assertEqual((between["status"], between["status_label"], between["status_reason"]),
                         ("waiting", ws.STATUS_LABELS["waiting"], "Between units"))
        self.assertEqual(ws.summary_of(between, [])["status_reason"], "Between units")
        _schemas().WorkstreamDetailResponse.model_validate(between)

    def test_a_merged_unit_serves_the_settled_merge_gate_without_changing_its_holds(self):
        landed = {"merged_prs": [{"repo": "acme/api", "number": 7}]}

        def merged(*gates: dict[str, Any], cards: Optional[list[dict[str, Any]]] = None) -> dict[str, Any]:
            return ws.project_workstream(_facts(cards or _verified_pr_unit(),
                                                meta={**landed, "change_gates": list(gates)}))

        bare = {"state": "pass", "method": "squash", "head_sha": SHA, "cells": [], "snapshot_ms": None,
                "stale": False, "ready_to_land": True}
        failing, closed = _gate(check="fail"), {**_gate(), "state": "merged"}
        for name, gates in (("no snapshot", ()), ("other head", (_gate(OTHER_SHA),)), ("short head", (_gate("a" * 7),)),
                            ("forge error", (_gate(ok=False),)), ("other change", ({**_gate(), "change_id": 8},))):
            with self.subTest(name):
                self.assertEqual(merged(*gates)["units"][0]["merge_gate"], bare)
        pinned = merged(failing)
        gate = pinned["units"][0]["merge_gate"]
        self.assertEqual({k: gate[k] for k in ("state", "head_sha", "snapshot_ms", "stale")},
                         {"state": "pass", "head_sha": SHA, "snapshot_ms": 1_798_761_600_000, "stale": False})
        self.assertEqual([c["value"] for c in gate["cells"]], ["Rejected", "Approved", "Up to date"])
        self.assertEqual(merged(closed)["units"][0]["merge_gate"]["cells"][0]["value"], "Passed")
        newer_error = _gate(ok=False, at="2027-01-02T00:00:00+00:00")  # the newest usable snapshot decides
        self.assertEqual(merged(_gate(), newer_error)["units"][0]["merge_gate"], bare)
        _schemas().WorkstreamDetailResponse.model_validate(pinned)
        held = ("state", "badge", "status_line", "stage_flow", "spine", "actions", "checks", "need")
        base = merged()
        self.assertEqual({k: pinned["units"][0][k] for k in held}, {k: base["units"][0][k] for k in held})
        self.assertEqual((pinned["status"], pinned["needs_you_count"]), (base["status"], base["needs_you_count"]))
        headless = [{**c, "pr": _pr(head=None)} for c in _verified_pr_unit()]
        self.assertEqual(merged(_gate(), cards=headless)["units"][0]["merge_gate"], {**bare, "head_sha": None})
        local = [{**c, "change": {"forge": "local"}} for c in _verified_pr_unit()]
        self.assertEqual(merged(_gate(), cards=local)["units"][0]["merge_gate"], bare)
        open_unit = ws.project_workstream(_facts(_verified_pr_unit(), meta={"change_gates": [failing]}))["units"][0]
        self.assertEqual((open_unit["merge_gate"]["state"], open_unit["state"]), ("fail", "attention"))

    def test_waiting_states(self):
        self.assertEqual(ws.project_workstream(_facts([_card("t_d", "define", "done", T0)]))["status"], "waiting")
        queued = ws.project_workstream(_facts([_card("t_b1", "build", "ready", T0, pr=_pr())]))
        self.assertEqual(queued["status"], "waiting")
        planned = ws.project_workstream(_facts(_verified_pr_unit(), meta={
            "planned_units": 2, "merged_prs": [{"repo": "acme/api", "number": 7}]}))
        self.assertEqual((planned["status"], planned["planned_units"], planned["done_units"]), ("waiting", 2, 1))

    def test_refresh_gate_and_recheck_panel_follow_the_open_change_and_the_served_panel(self):
        cards = _verified_pr_unit(panel_id=PANEL)
        detail = ws.project_workstream(_facts(cards, meta={"change_gates": [_gate()]}, gate_targets=[_target()]))
        unit = detail["units"][0]
        refresh, recheck = _kinds(unit)["refresh_gate"], _kinds(unit)["recheck_panel"]
        self.assertEqual((refresh["endpoint"], refresh["pins"], refresh["confirmation"], refresh["enabled"]),
                         ("/changes/acme-api/7/refresh-gate", {"expected_head_sha": SHA, "workstream": "ws-a"}, "none",
                          True))
        self.assertEqual((unit["panel"]["id"], recheck["endpoint"], recheck["pins"], recheck["confirmation"]),
                         (PANEL, "/panels/evaluate", {"panel_id": PANEL, "workstream": "ws-a"}, "none"))
        self.assertFalse(refresh["accepts_idempotency_key"] or recheck["accepts_idempotency_key"])
        self.assertEqual((detail["status"], detail["needs_you_count"]), ("needs_you", 1))  # neither is a human gate
        quiet = ws.project_workstream(_facts([_card("t_b1", "build", "running", T0, pr=_pr())],
                                             gate_targets=[_target()]))
        self.assertEqual((quiet["status"], quiet["needs_you_count"], _kinds(quiet["units"][0])["refresh_gate"]["enabled"]),
                         ("in_progress", 0, True))
        slug_pr = {**_pr(), "repo": "Acme-API"}  # a card may name its repository by registry slug
        by_slug = ws.project_workstream(_facts([_card("t_b1", "build", "done", T0, pr=slug_pr)],
                                               gate_targets=[_target()]))
        self.assertEqual(_kinds(by_slug["units"][0])["refresh_gate"]["endpoint"], "/changes/acme-api/7/refresh-gate")
        headless = ws.project_workstream(_facts([_card("t_b1", "build", "done", T0, pr=_pr(head=None))],
                                                gate_targets=[_target()]))
        self.assertEqual(_kinds(headless["units"][0])["refresh_gate"]["pins"], {"workstream": "ws-a"})
        for name, kw in {"no remote target": {}, "merged target": {"gate_targets": [_target(merged=True)]},
                         "other change": {"gate_targets": [_target(change_id=8)]},
                         "other repo": {"gate_targets": [_target(repo="zeta/web", repo_slug="zeta-web")]}}.items():
            with self.subTest(name):
                self.assertNotIn("refresh_gate", _kinds(ws.project_workstream(_facts(cards, **kw))["units"][0]))
        local = {"repo": "acme/api", "branch": "feat-x", "head_sha": SHA, "base_branch": "main"}
        branch = ws.project_workstream(_facts([_card("t_b1", "build", "done", T0, local_target=local)],
                                              gate_targets=[_target()]))
        self.assertNotIn("refresh_gate", _kinds(branch["units"][0]))
        for name, unit in {"no panel": ws.project_workstream(_facts(_verified_pr_unit()))["units"][0],
                           "unservable id": ws.project_workstream(_facts(_verified_pr_unit(panel_id="vp_1")))[
                               "units"][0]}.items():
            with self.subTest(name):
                self.assertNotIn("recheck_panel", _kinds(unit))
        merged = ws.project_workstream(_facts(cards, meta={"merged_prs": [{"repo": "acme/api", "number": 7}]},
                                              gate_targets=[_target()]))
        self.assertEqual((merged["units"][0]["state"], merged["units"][0]["actions"]), ("merged", []))

    def test_actions_validate_and_post_to_routes_accepting_their_pins(self):
        from dashboard import plugin_api as api

        allowed = {"/land-change": api._LAND_FIELDS, "/publish-change": api._PUBLISH_FIELDS,
                   "/countersign": api._COUNTERSIGN_FIELDS, "/trail/decisions": api._HUMAN_DECISION_FIELDS,
                   "/changes/acme-api/7/refresh-gate": api._REFRESH_GATE_FIELDS,
                   "/panels/evaluate": api._PANEL_EVALUATE_FIELDS}
        rejected = _verified_pr_unit()
        rejected[1].update(verdict="reject")
        built = [ws.project_workstream(_facts(_verified_pr_unit(panel_id=PANEL), meta={"change_gates": [_gate()]},
                                              gate_targets=[_target()])),
                 ws.project_workstream(_facts(rejected)),
                 ws.project_workstream(_facts([_card("t_ds", "design", "done", T0)]))]
        found = [a for d in built for a in [*d["actions"], *(a for u in d["units"] for a in u["actions"])]]
        self.assertEqual({a["kind"] for a in found}, {"land_change", "countersign", "approve_design",
                                                      "request_design_revision", "refresh_gate", "recheck_panel"})
        for act in found:
            with self.subTest(kind=act["kind"]):
                _schemas().ActionV2.model_validate(act)
                body = {**act["pins"], **{i["name"]: "x" for i in act["inputs"]}, "confirmed": True}
                self.assertEqual(set(body) - set(allowed[act["endpoint"]]), set())
                self.assertEqual(act["disabled_reason"] is None, act["enabled"])


class TestChangeLifecycleAndActive(unittest.TestCase):
    """`change_lifecycle` (served as unit ``change.state``) and the ``active`` workstream predicate."""

    def test_the_newest_stated_snapshot_at_any_head_decides_and_an_error_never_demotes(self):
        unit = {"kind": "pr", "number": 7, "repo": "acme/api", "merged": False, "cards": _verified_pr_unit()}
        merged = _gate(OTHER_SHA, at="2027-01-02T00:00:00+00:00") | {"state": "merged"}
        error = _gate(at="2027-01-03T00:00:00+00:00", ok=False) | {"state": None}
        local_forge = [{**c, "change": {"forge": "local"}} for c in _verified_pr_unit()]
        cases = [(unit, [], "unknown"), (unit, [_gate()], "open"), (unit, [_gate(), merged], "merged"),
                 (unit, [merged, _gate()], "merged"), (unit, [_gate() | {"state": "closed"}], "closed"),
                 (unit, [_gate(), error], "open"), (unit, [error], "unknown"),
                 (unit, [_gate(repo="acme/other")], "unknown"), (unit, [_gate() | {"change_id": 8}], "unknown"),
                 (unit, [_gate() | {"forge": "local"}], "unknown"), (unit, [_gate() | {"state": "draft"}], "unknown"),
                 ({**unit, "merged": True}, [_gate()], "merged"), ({**unit, "number": None}, [_gate()], "unknown"),
                 ({**unit, "kind": "local", "number": None}, [], "open"), ({**unit, "cards": local_forge}, [], "open"),
                 ({**unit, "kind": "unlinked"}, [_gate()], "unknown")]
        for index, (u, gates, want) in enumerate(cases):
            with self.subTest(index):
                self.assertEqual(change_lifecycle(u, gates), want)

    def test_a_forge_merged_change_is_served_and_never_lands_or_needs_you(self):
        merged = _gate() | {"state": "merged"}
        detail = ws.project_workstream(_facts(_verified_pr_unit(), meta={"change_gates": [merged]}))
        unit = detail["units"][0]
        self.assertEqual(unit["change"]["state"], "merged")
        self.assertEqual((unit["merge_state"], unit["spine"][-1], unit["badge"], unit["activity"], unit["change"]["merged_ms"]),
                         ("merged", "pass", "Merged", "merged", None))  # no landing row: no date is guessed
        land = _kinds(unit)["land_change"]
        self.assertEqual((land["enabled"], land["disabled_reason"]), (False, "The Change was merged on the forge."))
        self.assertEqual((detail["needs_you_count"], detail["active"]), (0, False))
        self.assertNotEqual(detail["status"], "needs_you")
        local = {"repo": "acme/api", "branch": "feat-x", "head_sha": SHA, "base_branch": "main"}
        branch = ws.project_workstream(_facts([_card("t_b1", "build", "done", T0, local_target=local)]))
        self.assertEqual(branch["units"][0]["change"]["state"], "open")

    def test_a_reply_on_a_forge_merged_change_is_settled_and_never_needs_you(self):
        merged = _gate() | {"state": "merged"}
        asking = [*_verified_pr_unit(), _card("t_q", "build", "blocked", T0 + 20, block_kind="needs_input", pr=_pr())]
        detail, attention = ws.project_view(_facts(asking, meta={"change_gates": [merged]}))
        self.assertEqual((detail["needs_you_count"], attention["reply"]), (0, []))
        self.assertNotEqual(detail["status"], "needs_you")
        self.assertEqual(_kinds(detail["units"][0])["land_change"]["enabled"], False)
        open_ = ws.project_view(_facts(asking, meta={"change_gates": [_gate()]}))
        self.assertEqual((open_[0]["needs_you_count"], len(open_[1]["reply"])), (1, 1))

    def test_active_needs_a_live_card_on_an_open_workstream_and_closed_needs_nothing(self):
        for status in ("running", "ready", "todo", "blocked", "triage"):
            with self.subTest(status):
                detail = ws.project_workstream(_facts([_card("t_1", "build", status, T0, pr=_pr())]))
                summary = ws.summary_of(detail, [])
                self.assertEqual((detail["active"], summary["active"]), (True, True))
        for status in ("done", "archived"):
            self.assertFalse(ws.project_workstream(_facts([_card("t_1", "build", status, T0, pr=_pr())]))["active"])
        waiting = [_card("t_q", "build", "blocked", T0, block_kind="needs_input", pr=_pr())]
        self.assertEqual(ws.project_workstream(_facts(waiting))["needs_you_count"], 1)
        closed = ws.project_workstream(_facts(waiting, meta={"closed": True}))
        self.assertEqual((closed["active"], closed["needs_you_count"]), (False, 0))
        self.assertNotEqual(closed["status"], "needs_you")
        self.assertEqual(ws.needs_you_counts([], waiting, [], closed=True), dict.fromkeys(ws.NEEDS_YOU_KINDS, 0))

    def test_a_trail_merged_unit_without_a_servable_change_stays_settled_and_never_actionable(self):
        from factonio.projections.workstream_units import lifecycle_unit

        asking = _card("t_q", "build", "blocked", T0, block_kind="needs_input", pr=_pr())
        facts = _facts([asking])
        row = {"key": "pr:acme/api#?", "kind": "pr", "number": None, "repo": "acme/api", "merged": True,
               "state": "merged", "cards": [asking], "actions": [], "specialist_review": None}
        self.assertFalse(lifecycle_unit(row, facts)["merged"])  # served non-merged: no Change to rest it on
        self.assertEqual(ws.needs_you_counts([row], [asking], [])["reply_blocked"], 0)
        self.assertEqual(ws.attention_facts(facts, [row], [])["reply"], [])
        self.assertEqual(ws.needs_you_counts([{**row, "merged": False}], [asking], [])["reply_blocked"], 1)


class TestListQueryAndPaging(unittest.TestCase):
    REGISTRY = {"acme-api": {"repo": "acme/api"}}

    def test_parse_list_query_rejects_bad_values(self):
        ok = ws.parse_list_query({"scope": "session", "session_id": "s1", "limit": "200", "status": "done",
                                  "repo": "acme-api"}, self.REGISTRY)
        self.assertEqual((ok.scope, ok.session_id, ok.limit, ok.status, ok.repo), ("session", "s1", 200, "done",
                                                                                  "acme/api"))
        self.assertEqual(ws.parse_list_query({}, self.REGISTRY), ws.ListQuery())
        self.assertEqual(ws.parse_list_query({"focus_session": "s1"}, self.REGISTRY).focus_session, "s1")
        self.assertEqual(ws.parse_list_query({"scope": "global", "focus_session": "s" * 200}, self.REGISTRY),
                         ws.ListQuery(focus_session="s" * 200))
        for bad in ({"scope": "session", "session_id": "s1", "focus_session": "s1"}, {"focus_session": ""},
                    {"focus_session": " "}, {"focus_session": "s" * 201}, {"focus_session": "a\x00b"},
                    {"scope": "all"}, {"scope": "session"}, {"scope": "session", "session_id": " "},
                    {"session_id": "s1"}, {"scope": "session", "session_id": "a\x00b"}, {"limit": "0"},
                    {"limit": "201"}, {"limit": "01"}, {"limit": "1.5"}, {"status": "blocked"}, {"repo": "nope"},
                    {"before": "!!"}, {"before": ws.encode_page_cursor(5, "ws-a") + "A"},
                    {"before": ws.encode_page_cursor(5, "../x")}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ws.parse_list_query(bad, self.REGISTRY)

    def test_keyset_pages_visit_every_summary_once_newest_first(self):
        rows = [{"workstream": f"ws-{i}", "created_ms": (i // 3) * 1000 or None, "status": ws.STATUSES[i % 5],
                 "repo": "acme/api" if i % 2 else None} for i in range(11)]
        seen: list[str] = []
        query = ws.ListQuery(limit=4)
        while True:
            page = ws.page_summaries(rows, query)
            seen += [r["workstream"] for r in page["workstreams"]]
            self.assertEqual(page["total_count"], 11)
            if not page["has_more"]:
                self.assertIsNone(page["next_cursor"])
                break
            query = ws.ListQuery(limit=4, before=ws.decode_page_cursor(page["next_cursor"]))
        self.assertEqual(seen, [r["workstream"] for r in sorted(rows, key=lambda r: (-(r["created_ms"] or 0),
                                                                                       r["workstream"]))])
        filtered = ws.page_summaries(rows, ws.ListQuery(status="done", repo="acme/api"))
        self.assertEqual([r["workstream"] for r in filtered["workstreams"]], ["ws-9"])
        self.assertEqual(filtered["counts"], {**dict.fromkeys(ws.STATUSES, 0), "done": 1})
        self.assertEqual(sum(filtered["counts"].values()), filtered["total_count"])
        for status in ws.STATUSES:  # counts cover the whole filtered set on every page, never another status
            pages, query = [], ws.ListQuery(limit=1, status=status)
            while True:
                pages.append(ws.page_summaries(rows, query))
                if not pages[-1]["has_more"]:
                    break
                query = ws.ListQuery(limit=1, status=status, before=ws.decode_page_cursor(pages[-1]["next_cursor"]))
            want = {s: (sum(1 for r in rows if r["status"] == s) if s == status else 0) for s in ws.STATUSES}
            with self.subTest(status=status):
                self.assertEqual([p["counts"] for p in pages], [want] * len(pages))
                self.assertEqual({p["total_count"] for p in pages}, {sum(want.values())})


def _receipt(slug: str, hook: str, status: str = "pass", branch: Optional[str] = None) -> dict[str, Any]:
    target = {"target_mode": "local", "branch": branch} if branch else {"target_mode": "pr", "pr_number": 7}
    return {"repo_slug": slug, **target, "status": status, "head_sha": SHA, "ts": "2027-01-01T00:00:00+00:00",
            "mechanical_checks": {"status": status, "failed_sub_checks": []}, "hooks": [{"name": hook, "status": status}]}


def _by_key(detail: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {u["key"]: u for u in detail["units"]}


class TestRepoScopedUnits(unittest.TestCase):
    ZETA = {"repo": "zeta/web", "number": 7, "head_sha": SHA}

    def _two_repo_cards(self) -> list[dict[str, Any]]:
        return [*_verified_pr_unit(),
                _card("t_z1", "build", "done", T0 + 1, pr=self.ZETA),
                _card("t_zc", "verify-code", "done", T0 + 12, pr=self.ZETA, parents=["t_z1"], verdict="pass"),
                _card("t_zb", "verify-behavior", "done", T0 + 13, pr=self.ZETA, parents=["t_z1"], verdict="pass")]

    def test_checks_and_stage_flow_read_the_same_repo_scoped_receipt(self):
        receipts = [_receipt("zeta-web", "eslint", "fail"), _receipt("acme-api", "ruff")]
        for key in ("mechanical_verifications", "deterministic_gates"):  # canonical and legacy meta keys
            with self.subTest(key=key):
                units = _by_key(ws.project_workstream(_facts(self._two_repo_cards(), meta={key: receipts})))
                acme, zeta = units["pr:acme/api#7"], units["pr:zeta/web#7"]
                self.assertEqual([(c["name"], c["state"]) for c in acme["checks"]], [("ruff", "pass")])
                self.assertEqual([(c["name"], c["state"]) for c in zeta["checks"]], [("eslint", "fail")])
                self.assertEqual((acme["spine"][1], zeta["spine"][1]), ("pass", "fail"))

    def test_local_units_never_read_another_repos_same_name_branch(self):
        local = {"repo": "acme/api", "branch": "feat", "head_sha": SHA, "base_branch": "main"}
        cards = [_card("t_b1", "build", "done", T0, local_target=local)]
        other = ws.project_workstream(_facts(cards, meta={"mechanical_verifications": [
            _receipt("zeta-web", "eslint", "fail", branch="feat")]}))["units"][0]
        self.assertEqual((other["checks"], other["spine"][1]), ([], "pending"))
        own = ws.project_workstream(_facts(cards, meta={"mechanical_verifications": [
            _receipt("zeta-web", "eslint", "fail", branch="feat"), _receipt("acme-api", "ruff", branch="feat")]}))
        self.assertEqual([c["name"] for c in own["units"][0]["checks"]], ["ruff"])

    def test_land_and_merge_gate_resolve_each_units_own_repository_policy(self):
        gates = [_gate(), _gate(repo="zeta/web")]
        detail = ws.project_workstream(_facts(self._two_repo_cards(), meta={"change_gates": gates},
                                              repo_policies={"zeta/web": ("auto", "merge", "zeta-web")}))
        units = _by_key(detail)
        acme, zeta = (_kinds(units[k])["land_change"] for k in ("pr:acme/api#7", "pr:zeta/web#7"))
        self.assertEqual((acme["enabled"], acme["pins"]["repo"], acme["pins"]["method"]), (True, "acme-api", "squash"))
        self.assertEqual((zeta["enabled"], zeta["pins"]["repo"], zeta["pins"]["method"]), (False, "zeta-web", "merge"))
        self.assertIn("merge_policy is auto", zeta["disabled_reason"])
        self.assertEqual([units[k]["merge_gate"]["method"] for k in ("pr:acme/api#7", "pr:zeta/web#7")],
                         ["squash", "merge"])
        self.assertEqual((detail["status"], detail["needs_you_count"]), ("needs_you", 1))
        unresolved = _by_key(ws.project_workstream(_facts(self._two_repo_cards(), meta={"change_gates": gates})))
        self.assertNotIn("land_change", _kinds(unresolved["pr:zeta/web#7"]))  # another repo, no policy: no land

    def test_local_branch_countersign_offers_a_branch_pinned_revoke(self):
        local = {"repo": "acme/api", "branch": "feat-x", "head_sha": SHA, "base_branch": "main"}
        cards = [_card("t_b1", "build", "done", T0, local_target=local),
                 _card("t_vc", "verify-code", "done", T0 + 1, local_target=local, parents=["t_b1"], verdict="reject"),
                 _card("t_vb", "verify-behavior", "done", T0 + 2, local_target=local, parents=["t_b1"],
                       verdict="pass")]
        sign = _kinds(ws.project_workstream(_facts(cards))["units"][0])["countersign"]
        self.assertEqual((sign["enabled"], sign["pins"]["change_id"]), (True, "feat-x"))
        row = {"id": "d_cs1", "decision": "countersign_rejection", "ts": "2026-09-21T12:00:00+00:00",
               "result": "countersigned", "is_superseded": False, "actor": "human",
               "evidence": {"repo": "acme/api", "change_id": "feat-x", "head_sha": SHA, "verify_card_ids": ["t_vc"]}}
        unit = ws.project_workstream(_facts(cards, meta={"governing_trail": [row]}))["units"][0]
        self.assertEqual(unit["state"], "countersigned")
        self.assertEqual(list(_kinds(unit)), ["revoke_countersign"])
        self.assertEqual(_kinds(unit)["revoke_countersign"]["pins"],
                         {"repo": "acme-api", "change_id": "feat-x", "revoke": "d_cs1"})

    def test_local_unit_pins_its_targets_slug_not_the_workstream_repository(self):
        local = {"repo": "acme/api", "branch": "feat-x", "head_sha": SHA, "base_branch": "main"}
        cards = [_card("t_b1", "build", "done", T0, local_target=local),
                 _card("t_vc", "verify-code", "done", T0 + 1, local_target=local, parents=["t_b1"], verdict="reject")]
        row = {"id": "d_cs1", "decision": "countersign_rejection", "ts": "2026-09-21T12:00:00+00:00",
               "result": "countersigned", "is_superseded": False, "actor": "human",
               "evidence": {"repo": "acme/api", "change_id": "feat-x", "head_sha": SHA, "verify_card_ids": ["t_vc"]}}
        home = {"meta": {"repo": "zeta/web"}, "registered_repo": "zeta-web"}
        for policies, slug in (({"acme/api": ("ask", "squash", "acme-registered")}, "acme-registered"),
                               ({"acme/api": ("ask", "squash", None)}, None), ({}, None)):
            with self.subTest(policies=policies):
                fresh = ws.project_workstream(_facts(cards, repo_policies=policies, **home))["units"][0]
                signed = ws.project_workstream(_facts(cards, repo_policies=policies, registered_repo="zeta-web",
                                                      meta={"repo": "zeta/web", "governing_trail": [row]}))
                pins = [_kinds(u).get(k, {}).get("pins", {}).get("repo")
                        for u, k in ((fresh, "countersign"), (signed["units"][0], "revoke_countersign"))]
                self.assertEqual(pins, [slug, slug])


class TestFailClosedVerdictsAndCountersign(unittest.TestCase):
    def test_round_verdicts_fold_parallel_lanes_fail_closed(self):
        lanes = [("reject", "pass", "reject"), ("pass", "inconclusive", "inconclusive"), ("pass", "pass", "pass")]
        for first, second, want in lanes:
            with self.subTest(lanes=(first, second)):
                cards = [_card("t_b1", "build", "done", T0, pr=_pr()),
                         _card("t_v1", "verify-code", "done", T0 + 1, pr=_pr(), parents=["t_b1"], verdict=first,
                               panel_id="vp_1"),
                         _card("t_v2", "verify-code", "done", T0 + 2, pr=_pr(), parents=["t_b1"], verdict=second,
                               panel_id="vp_1")]
                self.assertEqual(ws.rounds_view(cards, {})[0]["verdicts"], {"verify-code": want})
        rerun = [_card("t_b1", "build", "done", T0), _card("t_v1", "verify-code", "done", T0 + 1, verdict="reject"),
                 _card("t_v2", "verify-code", "done", T0 + 2, verdict="pass")]  # a re-run supersedes, a lane never
        self.assertEqual(ws.round_verdicts(rerun), {"verify-code": "pass"})

    def test_each_round_keeps_its_own_verdicts_after_a_retry(self):
        cards = [_card("t_b1", "build", "done", T0, pr=_pr()),
                 _card("t_vc1", "verify-code", "done", T0 + 10, pr=_pr(), parents=["t_b1"], verdict="reject"),
                 _card("t_vb1", "verify-behavior", "done", T0 + 11, pr=_pr(), parents=["t_b1"], verdict="pass"),
                 _card("t_b2", "build", "done", T0 + 100, pr=_pr()),
                 _card("t_vc2", "verify-code", "done", T0 + 110, pr=_pr(), parents=["t_b2"], verdict="pass"),
                 _card("t_vb2", "verify-behavior", "done", T0 + 111, pr=_pr(), parents=["t_b2"], verdict="pass")]
        unit = ws.project_workstream(_facts(cards))["units"][0]
        self.assertEqual([r["verdicts"] for r in unit["rounds"]],
                         [{"verify-code": "reject", "verify-behavior": "pass"},
                          {"verify-code": "pass", "verify-behavior": "pass"}])
        self.assertEqual((unit["spine"][2], unit["countersign"]), ("pass", None))  # round 2 superseded the reject
        self.assertNotIn("countersign", _kinds(unit))

    def test_panel_view_shows_the_most_severe_panel(self):
        panels = {p: {"consensus": c, "has_disagreement": False} for p, c in
                  (("vp_pass", "pass"), ("vp_pend", "pending"), ("vp_rej", "reject"), ("vp_inc", "inconclusive"))}
        for order, want in ((["vp_pass", "vp_rej"], "vp_rej"), (["vp_pass", "vp_pend"], "vp_pend"),
                            (["vp_inc", "vp_pend", "vp_pass"], "vp_inc"), (["vp_pass"], "vp_pass")):
            with self.subTest(order=order):
                panel = ws.panel_view({"panel_ids": order, "cards": []}, panels)
                self.assertEqual(panel["id"] if panel else None, want)
        self.assertIsNone(ws.panel_view({"panel_ids": ["vp_gone"], "cards": []}, panels))

    def test_countersign_follows_the_settled_failing_set_not_the_badge(self):
        blocked = [_card("t_b1", "build", "blocked", T0, pr=_pr(), block_kind="transient"),
                   _card("t_vc", "verify-code", "done", T0 + 10, pr=_pr(), parents=["t_b1"], verdict="inconclusive")]
        detail = ws.project_workstream(_facts(blocked, meta=OPEN))
        unit = detail["units"][0]
        self.assertEqual(unit["badge"], "Blocked")
        self.assertEqual((_kinds(unit)["countersign"]["enabled"], detail["needs_you_count"]), (True, 1))
        open_lane = _verified_pr_unit()
        open_lane[1].update(verdict="reject")
        open_lane[2].update(status="running", verdict=None, completed_at=None)
        detail = ws.project_workstream(_facts(open_lane))
        self.assertEqual((detail["units"][0]["badge"], detail["needs_you_count"]), ("Rejected", 0))
        self.assertNotIn("countersign", _kinds(detail["units"][0]))


class TestUnitTimersAndHostRoots(unittest.TestCase):
    def test_queued_unit_timers_are_integer_zero(self):
        detail = ws.project_workstream(_facts([_card("t_b1", "build", "ready", T0, pr=_pr(), completed_at=None)]))
        unit = detail["units"][0]
        self.assertEqual({k: unit[k] for k in ("active_seconds", "wall_seconds", "anchor_epoch_ms", "live_anchors_ms")},
                         {"active_seconds": 0, "wall_seconds": 0, "anchor_epoch_ms": None, "live_anchors_ms": []})
        _schemas().WorkstreamDetailResponse.model_validate(detail)

    def test_parallel_live_lanes_each_count_toward_the_unit_timer(self):
        cards = [_card("t_b1", "build", "done", T0, pr=_pr()),
                 _card("t_vc", "verify-code", "running", T0 + 100, pr=_pr(), parents=["t_b1"], completed_at=None),
                 _card("t_vb", "verify-behavior", "running", T0 + 100, pr=_pr(), parents=["t_b1"], completed_at=None)]
        runs = {"t_b1": [(T0, T0 + 100)], "t_vc": [(T0, T0 + 30), (T0 + 150, None)], "t_vb": [(T0 + 160, None)]}
        detail = ws.project_workstream(_facts(cards, attempts=ws.card_attempts(cards, runs)))
        unit = detail["units"][0]
        anchors = [int((T0 + 150) * 1000), int((T0 + 160) * 1000)]
        self.assertEqual((unit["active_seconds"], unit["live_anchors_ms"], unit["anchor_epoch_ms"]),
                         (100, anchors, anchors[0]))
        now = int((T0 + 400) * 1000)
        card_total = sum(c["active_seconds"] + ((now - c["anchor_epoch_ms"]) // 1000 if c["anchor_epoch_ms"] else 0)
                         for c in unit["rounds"][0]["cards"])
        self.assertEqual(unit["active_seconds"] + sum((now - a) // 1000 for a in unit["live_anchors_ms"]), card_total)
        _schemas().WorkstreamDetailResponse.model_validate(detail)

    def test_host_roots_hide_hermes_home_and_checkout_paths_in_served_text(self):
        with mock.patch.dict("os.environ", {"HERMES_HOME": "/srv/hermes-alt"}):
            roots = ws.host_roots({"acme-api": {"repo": "acme/api", "path": "/workspaces/acme-api/"}, "x": "junk"})
        self.assertIn("/workspaces/acme-api", roots)
        self.assertIn("/srv/hermes-alt", roots)
        self.assertNotIn("", roots)
        self.assertIsNone(ws.served_text("Fix /workspaces/acme-api/src/app.py", roots=roots))
        self.assertEqual(ws.served_text("Fix /workspaces/acme-api/src/app.py"), "Fix /workspaces/acme-api/src/app.py")
        cards = [_card("t_b1", "build", "done", T0, pr=_pr(), title="[build] Port /workspaces/acme-api/x",
                       model="/workspaces/acme-api/models/m")]
        text = json.dumps(ws.project_workstream(_facts(cards, host_roots=roots)))
        self.assertNotIn("/workspaces/acme-api", text)


class TestRejectedRoundsNeverLand(unittest.TestCase):
    """A round with an uncountersigned reject never reads as passed, whatever the card order / same-second ids."""

    ORDERS = {"verify-behavior later": ("t_b1", T0, "t_vc", T0 + 10, "t_vb", T0 + 11),
              "same second, build id last": ("t_zz", T0, "t_a1", T0, "t_a2", T0),
              "same second, behavior id first": ("t_zz", T0, "t_m1", T0, "t_a2", T0)}

    def _round(self, order: tuple[Any, ...], code: str = "reject", behavior: str = "pass") -> list[dict[str, Any]]:
        bid, bat, cid, cat, vid, vat = order
        return [_card(bid, "build", "done", bat, pr=_pr()),
                _card(cid, "verify-code", "done", cat, pr=_pr(), parents=[bid], verdict=code),
                _card(vid, "verify-behavior", "done", vat, pr=_pr(), parents=[bid], verdict=behavior)]

    def test_mixed_verdict_round_needs_you_to_countersign_and_never_lands(self):
        for (name, order), gates in ((o, g) for o in self.ORDERS.items() for g in ([], [_gate()])):
            with self.subTest(order=name, gate=bool(gates)):
                detail = ws.project_workstream(_facts(self._round(order), meta={"change_gates": gates}))
                unit = detail["units"][0]
                self.assertEqual((unit["state"], unit["badge"], unit["spine"][2], unit["countersign"]),
                                 ("attention", "Rejected", "fail", None))
                self.assertEqual((detail["status"], detail["needs_you_count"]),  # an open Change only
                                 ("needs_you", 1) if gates else ("attention", 0))
                self.assertTrue(_kinds(unit)["countersign"]["enabled"])
                self.assertFalse(_kinds(unit).get("land_change", {"enabled": False})["enabled"])

    def test_countersigned_round_with_or_without_a_gate_and_landing_when_green(self):
        for name, order in self.ORDERS.items():
            cards = self._round(order, behavior="reject")
            ids = sorted(c["id"] for c in cards[1:])
            row = {"id": "d_cs1", "decision": "countersign_rejection", "ts": "2026-09-21T12:00:00+00:00",
                   "result": "countersigned", "is_superseded": False, "actor": "human",
                   "evidence": {"repo": "acme/api", "change_id": 7, "head_sha": SHA, "verify_card_ids": ids}}
            for gates in ([], [_gate()]):
                with self.subTest(order=name, gate=bool(gates)):
                    detail = ws.project_workstream(_facts(cards, meta={"governing_trail": [row], "change_gates": gates}))
                    unit = detail["units"][0]
                    self.assertEqual((unit["state"], unit["countersign"]), ("countersigned",
                                                                            {"id": "d_cs1", "panel_id": None}))
                    self.assertTrue(_kinds(unit)["revoke_countersign"]["enabled"])
                    land = _kinds(unit)["land_change"]
                    self.assertEqual(land["enabled"], bool(gates), land["disabled_reason"])
                    self.assertEqual(unit["merge_state"], "ready" if gates else "not_started")
                    self.assertEqual(detail["status"] == "needs_you", bool(gates))
                    self.assertEqual(detail["needs_you_count"], 1 if gates else 0)

    def test_checks_carry_the_current_merge_gate_ci_rows(self):
        gate = _gate()
        gate["ci"]["checks"] = [{"name": "CI / unit-tests", "status": "pass"}, {"name": "CI / e2e", "status": "fail"}]
        receipts = [_receipt("acme-api", "ruff")]
        unit = ws.project_workstream(_facts(_verified_pr_unit(), meta={"change_gates": [gate],
                                                                       "mechanical_verifications": receipts}))["units"][0]
        self.assertEqual([(c["group"], c["name"], c["state"]) for c in unit["checks"]],
                         [("harness", "ruff", "pass"), ("ci", "CI / unit-tests", "pass"), ("ci", "CI / e2e", "fail")])
        self.assertEqual(unit["merge_gate"]["cells"][0], {"key": "ci", "label": "CI", "state": "bad", "value": "Rejected"})
        stale = ws.project_workstream(_facts(_verified_pr_unit(), meta={"change_gates": [_gate(OTHER_SHA)]}))
        self.assertEqual(stale["units"][0]["checks"], [])


class TestServedUnitTruth(unittest.TestCase):
    """`merge_state`, the closed `badge` vocabulary, `activity` and `change.merged_ms` (`workstream_units`)."""

    def test_a_green_forge_never_lifts_a_rejected_inconclusive_or_pending_ai_verification(self):
        running, rejected, inconclusive = _verified_pr_unit(), _verified_pr_unit(), _verified_pr_unit()
        running[2].update(status="running", verdict=None, completed_at=None)
        rejected[1]["verdict"], inconclusive[1]["verdict"] = "reject", "inconclusive"
        for name, cards, badge, activity in (
                ("rejected", rejected, "Rejected", "attention"),
                ("inconclusive", inconclusive, "Inconclusive", "attention"),
                ("pending", running, "Verifying", "running")):
            with self.subTest(name):
                detail = ws.project_workstream(_facts(cards, meta={"change_gates": [_gate()]}))
                unit = detail["units"][0]
                self.assertEqual((unit["merge_state"], unit["spine"][-1], unit["merge_gate"]["state"]),
                                 ("held", "pending", "pending"))
                self.assertEqual((unit["badge"], unit["activity"], unit["merge_gate"]["ready_to_land"]),
                                 (badge, activity, False))
                _schemas().WorkstreamDetailResponse.model_validate(detail)

    def test_merge_state_precedence(self):
        def state(ai: str = "pass", landable: bool = True, change: bool = True, gate: Any = "green", **unit: Any) -> str:
            gates = {"green": {"stale": False, "ci": "pass"}, "stale": {"stale": True, "ci": "pass"},
                     "ci": {"stale": False, "ci": "running"}, None: None}
            return ws.merge_state({"merged": False, "countersigned": False, **unit}, gates[gate], ai, landable, change)

        self.assertEqual(state(merged=True, change=False, gate=None, ai="fail"), "merged")
        self.assertEqual((state(change=False), state(gate=None)), ("not_started", "not_started"))
        for ai in ("fail", "warn", "pending", "running"):
            self.assertEqual(state(ai=ai, gate="ci"), "held", ai)
        self.assertEqual((state(gate="ci"), state(gate="stale")), ("checking", "checking"))
        self.assertEqual((state(landable=False), state(), state(ai="warn", countersigned=True)), ("held", "ready", "ready"))

    def test_the_closed_badge_vocabulary_keeps_ok_for_merged_only(self):
        word = wu.unit_word
        self.assertEqual(word("Countersigned", "muted", "merged", "merged"), ("Merged", "ok"))
        self.assertEqual(word("Passed", "ok", "ready", "open"), ("Ready to merge", "info"))
        self.assertEqual(word("Countersigned", "muted", "held", "open"), ("Held", "warn"))
        self.assertEqual(word("Waiting on CI", "warn", "checking", "open"), ("Checking", "info"))
        self.assertEqual(word("Pending", None, "held", "open"), ("Verifying", "info"))
        self.assertEqual(word("Passed", "ok", "not_started", None), ("Verifying", "info"))
        self.assertEqual(word("Rejected", "bad", "held", "closed"), ("Closed", "muted"))
        self.assertEqual(word("Needs reply", "warn", "not_started", "open"), ("Needs reply", "warn"))
        self.assertEqual(set(wu.UNIT_BADGES), set(_schemas().UnitBadgeV2.__args__))
        self.assertEqual(wu.UNIT_ACTIVITIES, _schemas().UnitActivityV2.__args__)

    def test_merged_ms_is_the_recorded_landing_of_the_correlated_merged_change_only(self):
        entry = {"repo": "acme/api", "number": 7, "ts": T0 + 100}

        def landed(*entries: dict[str, Any], gates: Any = ()) -> dict[str, Any]:
            meta = {"merged_prs": list(entries), "change_gates": list(gates)}
            return ws.project_workstream(_facts(_verified_pr_unit(), meta=meta))

        detail = landed(entry)
        unit = detail["units"][0]
        self.assertEqual(unit["change"]["merged_ms"], int((T0 + 100) * 1000))
        self.assertEqual((unit["merge_state"], unit["spine"][-1], unit["badge"], unit["tone"], unit["activity"]),
                         ("merged", "pass", "Merged", "ok", "merged"))
        _schemas().WorkstreamDetailResponse.model_validate(detail)
        self.assertEqual(landed({**entry, "ts": "2026-01-01T00:00:00Z"})["units"][0]["change"]["merged_ms"],
                         1767225600000)
        self.assertEqual(landed({**entry, "repo": None})["units"][0]["change"]["merged_ms"], int((T0 + 100) * 1000))
        for other in ({**entry, "ts": None}, {**entry, "ts": "soon"}, {"repo": "acme/api", "number": 7}):
            self.assertIsNone(landed(other)["units"][0]["change"]["merged_ms"], other)
        for other in ({**entry, "number": 8}, {**entry, "repo": "acme/web"}):  # not this Change: never merged
            unit = landed(other, gates=[_gate() | {"state": "merged"}])["units"][0]
            self.assertEqual((unit["change"]["state"], unit["change"]["merged_ms"]), ("merged", None), other)

    def test_merged_ms_of_a_local_branch_is_its_current_target_landing(self):
        target = {"repo": "acme/api", "branch": "feat-x", "head_sha": SHA, "base_branch": "main"}
        entry = {"repo": "acme/api", "number": None, "change_id": "feat-x", "head_sha": SHA, "base_branch": "main",
                 "ts": T0 + 100}
        cards = [_card("t_b1", "build", "done", T0, local_target=target)]
        for entries, want in (([entry], int((T0 + 100) * 1000)), ([{**entry, "head_sha": OTHER_SHA}], None), ([], None)):
            change = ws.project_workstream(_facts(cards, meta={"merged_prs": entries}))["units"][0]["change"]
            self.assertEqual((change["state"], change["merged_ms"]), ("merged" if want else "open", want))

    def test_a_late_card_for_an_older_landed_head_never_dates_the_current_head(self):
        old = {"repo": "acme/api", "branch": "feat-x", "head_sha": SHA, "base_branch": "main"}
        cards = [_card("t_b1", "build", "done", T0, local_target=old),
                 _card("t_b2", "build", "done", T0 + 20, local_target={**old, "head_sha": OTHER_SHA}),
                 _card("t_v1", "verify-code", "done", T0 + 30, local_target=old, parents=["t_b1"], verdict="pass")]
        row = {"repo": "acme/api", "number": None, "change_id": "feat-x", "base_branch": "main"}
        landed = [{**row, "head_sha": SHA, "ts": T0 + 10}, {**row, "head_sha": OTHER_SHA, "ts": T0 + 25}]
        for entries, want in ((landed, ("merged", int((T0 + 25) * 1000))), (landed[:1], ("open", None))):
            change = ws.project_workstream(_facts(cards, meta={"merged_prs": entries}))["units"][0]["change"]
            self.assertEqual((change["head_sha"], change["state"], change["merged_ms"]), (OTHER_SHA, *want))

    def test_live_running_and_gate_wait_activity_outrank_a_closed_change(self):
        closed = {"change_gates": [_gate() | {"state": "closed"}]}
        pending = {"repo": "acme/api", "target_mode": "pr", "pr_number": 7, "status": "pending", "ts": T0 + 100, "head_sha": SHA}
        for state, cards, meta, want in (
                ("running", [_card("t_b1", "build", "running", T0, pr=_pr())], closed, "running"),
                ("gate_wait", _verified_pr_unit(), {**closed, "mechanical_verifications": [pending]}, "running"),
                ("done", _verified_pr_unit(), closed, "closed")):
            with self.subTest(state):
                detail = ws.project_workstream(_facts(cards, meta=meta))
                [listed] = ws.summary_of(ws.with_attention(detail, {}), [])["units"]
                unit = detail["units"][0]
                self.assertEqual((unit["state"], unit["change"]["state"]), (state, "closed"))
                self.assertEqual((unit["activity"], listed["activity"]), (want, want))

    def test_the_schema_fails_closed_on_an_untruthful_merge_gate(self):
        detail = ws.project_workstream(_facts(_verified_pr_unit(), meta={"change_gates": [_gate()]}))
        unit = detail["units"][0]
        passed = {"spine": [*unit["spine"][:3], "pass"], "stage_flow": [*unit["stage_flow"][:3],
                                                                      {**unit["stage_flow"][3], "status": "pass"}]}
        for bad in (passed, {"badge": "Merged"}, {"tone": "ok"},
                    {"merge_state": "merged"}, {"activity": "merged"}, {"badge": "Passed"},
                    {"change": {**unit["change"], "merged_ms": 1}},
                    {"merge_gate": {**unit["merge_gate"], "state": "pass"}}):
            with self.subTest(bad), self.assertRaises(ValueError):
                _schemas().WorkstreamDetailResponse.model_validate({**detail, "units": [{**unit, **bad}]})


def _flow(*statuses: str) -> list[dict[str, Any]]:
    return [{"stage": s, "status": status} for (s, _), status in zip(ws.UNIT_STAGES, statuses, strict=True)]


class TestUnitEnrichments(unittest.TestCase):
    def test_featured_stage_prefers_running_then_fail_then_warn_then_the_furthest_reached(self):
        for statuses, want in ((("pass", "fail", "running", "pending"), "ai_verification"),
                               (("pass", "warn", "fail", "pending"), "ai_verification"),
                               (("pass", "warn", "pass", "pending"), "mechanical_verification"),
                               (("pass", "pass", "skipped", "pending"), "mechanical_verification"),
                               (("pass", "pass", "pass", "pass"), "merge_gate"),
                               (("pending", "skipped", "pending", "pending"), "build")):
            with self.subTest(statuses=statuses):
                self.assertEqual(ws.featured_stage(_flow(*statuses)), want)

    def test_mechanical_verification_is_timed_by_its_receipt(self):
        def mv(**receipt: Any) -> dict[str, Any]:
            meta = {"mechanical_verifications": [{**_receipt("acme-api", "ruff"), **receipt}]}
            return ws.project_workstream(_facts(_verified_pr_unit(), meta=meta))["units"][0]["stage_flow"][1]

        end = 1_798_761_600_000  # 2027-01-01T00:00:00Z
        self.assertEqual((mv(duration_s=68.4)["started_ms"], mv(duration_s=68.4)["ended_ms"]), (end - 68_400, end))
        for bad in (None, -1, float("nan"), float("inf"), True, "68", 1e308, end / 1000):
            with self.subTest(duration=bad):
                self.assertEqual((mv(duration_s=bad)["started_ms"], mv(duration_s=bad)["ended_ms"]), (None, end))
        self.assertEqual(mv(duration_s=68.4, ts="bogus")["started_ms"], None)

    def test_merge_gate_runs_from_ai_verification_end_to_its_settled_snapshot(self):
        cards = _verified_pr_unit()  # AI Verification ends at T0 + 16 (t_vb's current attempt runs 5s from T0 + 11)
        runs = {c["id"]: [(c["created_at"], c["completed_at"])] for c in cards}
        flow = ws.project_workstream(_facts(cards, meta={"change_gates": [_gate()]},
                                            attempts=ws.card_attempts(cards, runs)))["units"][0]["stage_flow"]
        self.assertEqual((flow[3]["status"], flow[3]["started_ms"], flow[3]["ended_ms"]),
                         ("pending", int((T0 + 16) * 1000), None))  # green but unmerged: not settled yet
        running = ws.project_workstream(_facts(cards, meta={"change_gates": [_gate(check="running")]}))
        self.assertEqual(running["units"][0]["stage_flow"][3]["ended_ms"], None)
        inverted = ws._stage("merge_gate", "Merge Gate", "pass", 2, 1)  # never served as ended < started
        self.assertEqual((inverted["started_ms"], inverted["ended_ms"]), (None, None))
        with self.assertRaises(ValueError):
            _schemas().StageV2.model_validate({"stage": "build", "label": "Build", "status": "pass",
                                               "started_ms": 2, "ended_ms": 1})

    def test_checks_formal_row_durations_ci_links_fast_path_and_cell_words(self):
        receipt = {**_receipt("acme-api", "ruff"), "formal_spec": "pass", "blackbox_mode": "mechanical_only",
                   "check_group_durations": {"formal": 3.5}}
        receipt["hooks"][0]["duration_s"] = 1.25
        gate = _gate()
        gate["ci"]["checks"] = [{"name": "e2e", "status": "pass", "duration_s": 60, "url": "https://ci.example/1"},
                                {"name": "lint", "status": "fail", "url": "http://ci.example/2"}]
        gate["reviews"], gate["branch"] = {"approved": False}, {"behind": True}
        detail = ws.project_workstream(_facts(_verified_pr_unit(), meta={"change_gates": [gate],
                                                                         "mechanical_verifications": [receipt]}))
        unit = detail["units"][0]
        self.assertEqual([(c["group"], c["name"], c["state"], c["duration_seconds"], c["url"]) for c in unit["checks"]],
                         [("harness", "ruff", "pass", 1.25, None), ("formal", "Formal", "pass", 3.5, None),
                          ("ci", "e2e", "pass", 60.0, "https://ci.example/1"), ("ci", "lint", "fail", None, None)])
        self.assertEqual({c["repro_command"] for c in unit["checks"]}, {None})
        self.assertEqual([c["value"] for c in unit["merge_gate"]["cells"]], ["Rejected", "Changes requested", "Behind"])
        self.assertIs(unit["fast_path"], True)
        _schemas().WorkstreamDetailResponse.model_validate(detail)
        plain = ws.project_workstream(_facts(_verified_pr_unit(), meta={
            "mechanical_verifications": [_receipt("acme-api", "ruff")]}))["units"][0]
        self.assertEqual(([c["group"] for c in plain["checks"]], plain["fast_path"]), (["harness"], False))
        for snap, words in (({"clear_confirmed": True}, {"mergeable": True}), ({}, {})):
            cells = ws._gate_cells({"reviews": snap, "branch": words}, "none")
            self.assertEqual([c["value"] for c in cells], ["No checks", *(("Approved", "Up to date") if snap else
                                                                          ("Pending", None))])
        for reviews, word in (({"approved": False, "review_decision": "REVIEW_REQUIRED"}, "Pending"),
                              ({"approved": False, "review_decision": "CHANGES_REQUESTED"}, "Changes requested"),
                              ({"approved": False, "review_decision": None}, "Changes requested"),
                              ({"approved": True, "review_decision": "APPROVED", "clear_confirmed": True}, "Approved")):
            self.assertEqual(ws._gate_cells({"reviews": reviews}, "pass")[1]["value"], word, reviews)
        self.assertEqual([ws._gate_cells({"branch": {"conflicts": True}}, ci)[0]["value"] for ci in
                          ("pass", "running", "pending", "weird")], ["Passed", "Running", "Running", None])
        self.assertEqual(ws._gate_cells({"branch": {"conflicts": True}}, "pass")[2]["value"], "Conflicts")

    def test_forge_reported_ci_links_reach_served_checks_through_the_stored_gate_snapshot(self):
        from factonio.repos.pr_gate import _classify_contexts
        from factonio.trail.gate_snapshots import build_gate_snapshot, public_gate_snapshot

        run = {"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "SUCCESS"}
        contexts = [{**run, "name": "unit", "detailsUrl": "https://github.com/acme/api/actions/runs/1/job/2"},
                    {"__typename": "StatusContext", "context": "legacy", "state": "FAILURE",
                     "targetUrl": "https://ci.example.com/build/3"},
                    {**run, "name": "plain", "detailsUrl": "http://ci.example.com/4"},
                    {**run, "name": "blank", "detailsUrl": ""}, {**run, "name": "script", "detailsUrl": "javascript:x"},
                    {**run, "name": "missing"},
                    {"__typename": "StatusContext", "context": "old", "state": "SUCCESS", "targetUrl": None}]
        details: list[dict[str, Any]] = []
        _classify_contexts(contexts, details)
        gate = {"ok": True, "repo": "acme/api", "state": "OPEN", "head_sha": SHA, "base_branch": "main", "check_details": details,
                "mergeable": "MERGEABLE", "review_decision": "APPROVED", "unresolved_threads": []}
        snapshot = public_gate_snapshot(build_gate_snapshot(
            gate, repo_slug="acme-api", forge="github", change_id=7, url="https://github.com/acme/api/pull/7",
            entry_has_required_checks=True, source="change_gate", checked_at="2027-01-01T00:00:00+00:00"))
        detail = ws.project_workstream(_facts(_verified_pr_unit(), meta={"change_gates": [snapshot]}))
        ci = [(c["name"], c["url"]) for c in detail["units"][0]["checks"] if c["group"] == "ci"]
        self.assertEqual(ci, [("unit", "https://github.com/acme/api/actions/runs/1/job/2"),
                              ("legacy", "https://ci.example.com/build/3"), ("plain", None), ("blank", None),
                              ("script", None), ("missing", None), ("old", None)])
        _schemas().WorkstreamDetailResponse.model_validate(detail)

    def test_retry_land_label_and_unit_summary_fields(self):
        cards = _verified_pr_unit()
        cards[1].update(verdict="reject")
        self.assertIsNone(ws.project_workstream(_facts(cards))["units"][0]["retry"])
        retry = [*cards, _card("t_b2", "build", "running", T0 + 30, pr=_pr(), completed_at=None)]
        for max_retries, rounds in ((3, 4), (0, 1), (True, None), (-1, None), ("3", None), (None, None)):
            with self.subTest(max_retries=max_retries):
                unit = ws.project_workstream(_facts(retry, meta={"max_retries": max_retries}))["units"][0]
                self.assertEqual(unit["retry"], {"round": 2, "max_rounds": rounds})
                self.assertEqual(unit["featured_stage"], "build")
        detail = ws.project_workstream(_facts(_verified_pr_unit(), meta={"change_gates": [_gate()]}))
        self.assertEqual(_kinds(detail["units"][0])["land_change"]["label"], "Land #7")
        [unit] = ws.summary_of(detail, [])["units"]
        copied = ("badge", "tone", "change", "featured_stage", "merge_state", "activity", "status_line",
                  "active_seconds", "live_anchors_ms", "need", "retry_summary")
        self.assertEqual(list(unit), ["key", "title", "state", "spine", *copied])
        self.assertEqual({k: unit[k] for k in copied}, {k: detail["units"][0][k] for k in copied})
        self.assertEqual((unit["status_line"], unit["need"]), ("Ready to merge", None))  # no inbox item: the badge
        item = {"id": "land_change-0123456789abcdef", "kind": "land_change", "needs_you": True, "context": "W"}
        attached = ws.with_attention(detail, {unit["key"]: item})
        [land] = ws.summary_of(attached, [])["units"]
        self.assertEqual((land["status_line"], land["need"], land["activity"]),
                         ("Land #7", {"item_id": item["id"], "kind": "land_change"}, "needs_you"))
        self.assertEqual({k: land[k] for k in copied}, {k: attached["units"][0][k] for k in copied})
        self.assertEqual(ws.with_attention(detail, {"other": item}), detail)
        need = {"item_id": item["id"], "kind": "land_change", "title": "Unit", "unit_key": unit["key"]}
        _schemas().WorkstreamSummaryV2.model_validate(ws.summary_of(attached, [need]))
        _schemas().WorkstreamDetailResponse.model_validate(attached)

    def test_status_line_first_match(self):
        def unit(state: str, stage: str = "build", **kw: Any) -> dict[str, Any]:
            return {"state": state, "featured_stage": stage, "badge": "Rejected", "change": None, "checks": [],
                    "rounds": [], **kw}

        def cards(*rows: tuple[str, str]) -> list[dict[str, Any]]:
            return [{"index": 1, "cards": [{"phase": p, "status": st_, "model_short": "opus"} for p, st_ in rows]}]

        def checks(group: str, *states: str) -> list[dict[str, Any]]:
            return [{"group": group, "state": state} for state in states]

        def item(kind: str, needs_you: bool = True, context: Any = None) -> dict[str, Any]:
            return {"id": f"{kind}-0", "kind": kind, "needs_you": needs_you, "context": context}

        pr = {"forge": "github", "change_id": 352, "url": None, "head_sha": None}
        ci = checks("ci", "pass", "pass", "pass", "pass", "pass", "fail", "running") + checks("harness", "pass")
        cases = [
            (unit("done", change=pr), item("land_change"), "Land #352"),
            (unit("done", change={**pr, "change_id": "feat-x"}), item("land_change"), "Land change"),
            (unit("needs_input"), item("reply_blocked", context="Which queue?"), "Blocked card"),
            (unit("gate_wait", checks=ci), item("publish_change"), "Publish change"),
            (unit("attention"), item("review_rejection", False, "Retry 2 of 3 is running"), "Retry 2 of 3 is running"),
            (unit("attention"), item("review_rejection", False), "Rejected"),
            (unit("gate_wait", checks=ci), None, "Waiting on CI · CI 5/7"),
            (unit("gate_wait"), None, "Waiting on CI"),
            (unit("running", rounds=cards(("build", "running"))), None, "Build · opus"),
            (unit("running", rounds=cards(("verify-code", "done"))), None, "Build"),
            (unit("running", "mechanical_verification", checks=checks("harness", "pass", "running")), None,
             "Mechanical Verification · Harness 1/2"),
            (unit("running", "ai_verification", rounds=cards(("build", "done"), ("verify-code", "done"),
                                                              ("verify-code", "running"),
                                                              ("verify-behavior", "running"))), None,
             "AI Verification · Code 1/2 · Behavior 0/1"),
            (unit("running", "ai_verification", rounds=cards(("verify-behavior", "done"))), None,
             "AI Verification · Behavior 1/1"),
            (unit("running", "merge_gate", checks=ci), None, "Merge Gate · CI 5/7"),
            (unit("queued"), None, "Queued"),
            (unit("merged"), None, "Merged"),
            (unit("attention"), None, "Rejected"),
            (unit("attention"), item("review_rejection", False, "  "), "Rejected"),
        ]
        for case, hit, want in cases:
            with self.subTest(want=want):
                self.assertEqual(ws.status_line(case, hit), want)
        long = ws.status_line(unit("attention"), item("review_rejection", False, "x" * 300))
        self.assertTrue(0 < len(long) <= ws.STATUS_LINE_MAX and long.startswith("x"), long)
        self.assertEqual(ws.status_line(unit("attention", badge=" "), item("review_rejection", False, " ")), "attention")

    def test_framing_cards_are_the_unit_less_define_and_design_cards_oldest_first(self):
        cards = [_card("t_ds", "design", "running", T0 + 1), _card("t_df", "define", "done", T0),
                 *_verified_pr_unit()]
        detail = ws.project_workstream(_facts(cards, attempts={"t_ds": (1_790_000_100_000, None)},
                                              arenas=[{"arena_id": "ar_1", "candidates": [{}, {}]}]))
        self.assertEqual([(c["id"], c["phase"], c["status"]) for c in detail["framing_cards"]],
                         [("t_df", "define", "done"), ("t_ds", "design", "running")])
        self.assertEqual((detail["framing_cards"][1]["active_seconds"], detail["framing_cards"][1]["anchor_epoch_ms"]),
                         (0, 1_790_000_100_000))
        self.assertEqual(detail["arenas"][0]["candidate_count"], 2)
        _schemas().WorkstreamDetailResponse.model_validate(detail)
        need = {"item_id": "approve_design-0", "kind": "approve_design"}
        summary = ws.summary_of(detail, [], need, True)
        self.assertEqual((summary["framing_need"], summary["in_session"]), (need, True))
        self.assertEqual(summary["framing_active"], {"phase": "design", "label": "Design", "vendor": None,
                                                     "model_short": None, "active_seconds": 0,
                                                     "anchor_epoch_ms": 1_790_000_100_000})
        cards[0].update(status="done")
        idle = ws.summary_of(ws.project_workstream(_facts(cards)), [])
        self.assertEqual((idle["framing_active"], idle["framing_need"], idle["in_session"]), (None, None, None))
        fresh = ws.summary_of(ws.project_workstream(_facts([_card("t_df", "define", "running", T0, model="a/m")])), [])
        self.assertEqual(fresh["framing_active"], {"phase": "define", "label": "Define", "vendor": None,
                                                   "model_short": "m", "active_seconds": None, "anchor_epoch_ms": None})

    def test_summary_needs_must_be_the_first_needs_you_items(self):
        cards = _verified_pr_unit()
        cards[1].update(verdict="reject")
        detail = ws.project_workstream(_facts(cards, meta=OPEN))
        need = {"item_id": "review_rejection-0", "kind": "review_rejection", "title": "x", "unit_key": None}
        _schemas().WorkstreamSummaryV2.model_validate(ws.summary_of(detail, [need]))
        for needs in ([], [need, need]):
            with self.subTest(n=len(needs)), self.assertRaises(ValueError):
                _schemas().WorkstreamSummaryV2.model_validate(ws.summary_of(detail, needs))


def _attached(cards: list[dict[str, Any]], **kw: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """``(detail, summary)`` exactly as the `/v2/workstreams` routes attach inbox refs, both schema-validated."""
    view = ws.project_view(_facts(cards, **kw))
    refs = inbox.workstream_refs(view)
    detail = ws.with_attention(view[0], refs["units"], refs["framing_items"])
    summary = ws.summary_of(detail, refs["needs"], refs["framing_need"])
    _schemas().WorkstreamDetailResponse.model_validate(detail)
    _schemas().WorkstreamSummaryV2.model_validate(summary)
    return detail, summary


def _steps(detail: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {s["phase"]: s for s in detail["framing_steps"]}


class TestFramingSteps(unittest.TestCase):
    def test_every_step_status_from_the_served_framing(self):
        units = _verified_pr_unit()
        cases = {
            "pending": ([], "define"),
            "running": ([_card("t_df", "define", "running", T0)], "define"),
            "pass": ([_card("t_df", "define", "done", T0)], "define"),
            "awaiting": ([_card("t_df", "define", "done", T0), _card("t_ds", "design", "done", T0 + 9)], "design"),
            "warn": ([_card("t_df", "define", "done", T0, verdict="inconclusive")], "define"),
            "fail": ([_card("t_df", "define", "blocked", T0, block_kind="needs_input")], "define"),
            "skipped": ([_card("t_df", "define", "done", T0), *units], "design"),
        }
        self.assertEqual(set(cases), set(framing.FRAMING_STATUSES))
        for status, (cards, phase) in cases.items():
            with self.subTest(status=status):
                detail, summary = _attached(cards)
                self.assertEqual([s["phase"] for s in detail["framing_steps"]], ["define", "design"])
                self.assertEqual([s["label"] for s in detail["framing_steps"]], ["Define", "Design"])
                self.assertEqual(_steps(detail)[phase]["status"], status)
                self.assertEqual(summary["framing_steps"], detail["framing_steps"])
        self.assertEqual([s["status"] for s in _attached(units)[0]["framing_steps"]], ["skipped", "skipped"])
        design_only = _attached([_card("t_ds", "design", "running", T0)])[0]
        self.assertEqual([s["status"] for s in design_only["framing_steps"]], ["skipped", "running"])
        reject = _attached([_card("t_df", "define", "done", T0, verdict="reject")])[0]
        self.assertEqual(_steps(reject)["define"]["status"], "warn")

    def test_running_define_with_a_queued_design_keeps_both_latest_cards_and_live_timers(self):
        cards = [_card("t_df", "define", "running", T0, vendor="anthropic", model="anthropic/claude-opus-5-5"),
                 _card("t_ds", "design", "ready", T0 + 3, vendor="openai", model="openai/gpt-6.1")]
        detail, _ = _attached(cards, attempts={"t_df": (1_790_000_007_000, None)})
        define, design = detail["framing_steps"]
        self.assertEqual((define["status"], design["status"]), ("running", "pending"))
        self.assertEqual(define["latest"], {"card_id": "t_df", "title": "t_df", "status": "running",
                                            "vendor": "anthropic", "model_short": "claude-opus-5-5",
                                            "active_seconds": 0, "anchor_epoch_ms": 1_790_000_007_000})
        self.assertEqual(design["latest"], {"card_id": "t_ds", "title": "t_ds", "status": "ready",
                                            "vendor": "openai", "model_short": "gpt-6.1", "active_seconds": None,
                                            "anchor_epoch_ms": None})
        self.assertEqual((define["started_ms"], define["ended_ms"], define["wall_seconds"]),
                         (1_790_000_007_000, None, None))  # its open run, never its creation
        self.assertEqual((design["card_count"], design["need"]), (1, None))

    def test_card_counts_spans_and_arenas_per_phase(self):
        cards = [_card("t_d1", "define", "done", T0), _card("t_d2", "define", "done", T0 + 20, completed_at=T0 + 65),
                 _card("t_ds", "design", "running", T0 + 70), *_verified_pr_unit()]
        arenas = [{"arena_id": "ar_1", "target": "define", "candidates": [{}]},
                  {"arena_id": "ar_2", "target": "design", "candidates": []},
                  {"arena_id": "ar_3", "candidates": []}, {"arena_id": "../bad", "target": "design"}]
        attempts = {"t_d1": (int(T0 * 1000), int((T0 + 9) * 1000)), "t_d2": (int((T0 + 30) * 1000), int((T0 + 65) * 1000))}
        define, design = _attached(cards, arenas=arenas, attempts=attempts)[0]["framing_steps"]
        self.assertEqual((define["card_count"], define["latest"]["card_id"], define["arena_count"]), (2, "t_d2", 2))
        self.assertEqual((define["started_ms"], define["ended_ms"], define["wall_seconds"]),
                         (int((T0 + 30) * 1000), int((T0 + 65) * 1000), 35))  # the newest card's current attempt
        self.assertEqual((design["card_count"], design["arena_count"], design["wall_seconds"]), (1, 1, None))

    def test_each_step_links_its_own_first_needs_you_item(self):
        detail, summary = _attached([_card("t_df", "define", "done", T0), _card("t_ds", "design", "done", T0 + 9)])
        design = _steps(detail)["design"]
        self.assertEqual(design["need"], summary["framing_need"])
        self.assertEqual(design["need"]["kind"], "approve_design")
        self.assertIsNone(_steps(detail)["define"]["need"])
        blocked = [_card("t_df", "define", "blocked", T0, block_kind="needs_input"),
                   _card("t_x", "notes", "blocked", T0 + 1, block_kind="needs_input")]
        detail, summary = _attached(blocked)
        replies = {i["card_id"]: {"item_id": i["id"], "kind": i["kind"]}
                   for i in inbox.workstream_items(ws.project_view(_facts(blocked)))}
        self.assertEqual(_steps(detail)["define"]["need"], replies["t_df"])
        self.assertEqual((summary["needs_you_count"], len(replies)), (2, 2))
        self.assertIsNone(_steps(detail)["design"]["need"])
        hard = _attached([_card("t_df", "define", "blocked", T0, block_kind="capability")])[0]
        self.assertEqual((_steps(hard)["define"]["status"], _steps(hard)["define"]["need"]), ("fail", None))
        bare = ws.project_workstream(_facts([_card("t_ds", "design", "done", T0)]))
        self.assertIsNone(_steps(bare)["design"]["need"])

    def test_human_decision_count_is_the_loaded_ledger_count(self):
        detail, summary = _attached([_card("t_ds", "design", "done", T0)], human_decisions=2)
        self.assertEqual((detail["human_decision_count"], summary["human_decision_count"]), (2, 2))
        self.assertIsNone(_attached([])[0]["human_decision_count"])

    def test_schema_rejects_malformed_framing_steps(self):
        detail, summary = _attached([_card("t_df", "define", "running", T0)])
        model = _schemas().WorkstreamSummaryV2
        bad = [list(reversed(summary["framing_steps"])), summary["framing_steps"][:1],
               [{**summary["framing_steps"][0], "status": "queued"}, summary["framing_steps"][1]],
               [{**summary["framing_steps"][0], "card_count": -1}, summary["framing_steps"][1]]]
        for steps in bad:
            with self.subTest(steps=steps), self.assertRaises(ValueError):
                model.model_validate({**summary, "framing_steps": steps})
        with self.assertRaises(ValueError):
            model.model_validate({**summary, "human_decision_count": -1})


# --- Hypothesis properties (list/detail agreement, status invariants) ------------------------------------------

_PHASES = ("define", "design", "build", "verify-code", "verify-behavior")
_STATUSES = ("todo", "ready", "running", "blocked", "triage", "done")


def _cards_strategy() -> Any:
    card = st.tuples(st.sampled_from(_PHASES), st.sampled_from(_STATUSES),
                     st.sampled_from((None, "pass", "reject", "inconclusive")), st.sampled_from((None, 1, 2)),
                     st.sampled_from((None, "needs_input", "transient")), st.integers(0, 3))
    return st.lists(card, min_size=1, max_size=8)


def _build_cards(raw: list[tuple[Any, ...]]) -> list[dict[str, Any]]:
    cards = []
    for i, (phase, status, verdict, number, block, parent) in enumerate(raw):
        extra = {"pr": _pr(number) if number and phase in ("build", "verify-code", "verify-behavior") else None,
                 "verdict": verdict if phase.startswith("verify") else None, "block_kind": block,
                 "parents": [f"t_{parent}"] if parent < i else []}
        cards.append(_card(f"t_{i}", phase, status, T0 + i, **extra))
    return cards


@unittest.skipIf(given is None, "Hypothesis is not installed (the property-tests hook runs these)")
class TestV2WorkstreamProperties(unittest.TestCase):
    if given is not None:
        @settings(max_examples=150, deadline=None, derandomize=True, database=None)
        @given(_cards_strategy(), st.sampled_from(("ask", "auto")), st.booleans())
        def test_status_invariants_and_list_detail_agreement(self, raw, policy, merged):
            cards = _build_cards(raw)
            meta = {"merged_prs": [{"repo": "acme/api", "number": 1}] if merged else [], "change_gates": [_gate()]}
            detail = ws.project_workstream(_facts(cards, meta=meta, merge_policy=policy))
            summary = ws.summary_of(detail, [])
            self.assertEqual([u["key"] for u in summary["units"]], [u["key"] for u in detail["units"]])
            self.assertEqual((summary["status"], summary["title"]), (detail["status"], detail["title"]))
            self.assertEqual(detail["tone"], ws.STATUS_TONES[detail["status"]])
            if detail["running_count"]:
                self.assertNotEqual(detail["status"], "done")
            human = any(c["status"] == "blocked" and c["block_kind"] == "needs_input" for c in cards)
            if detail["status"] == "needs_you":
                self.assertGreater(detail["needs_you_count"], 0)
            if human and not merged:
                self.assertEqual(detail["status"], "needs_you")
            for unit, row in zip(detail["units"], summary["units"], strict=True):
                for key in ("status_line", "active_seconds", "live_anchors_ms", "need"):
                    self.assertEqual(row[key], unit[key], key)
                self.assertTrue(unit["status_line"].strip() and len(unit["status_line"]) <= ws.STATUS_LINE_MAX)
                if unit["active_seconds"] is None:  # unavailable (missing evidence): no clock at all
                    self.assertEqual((unit["live_anchors_ms"], unit["anchor_epoch_ms"]), ([], None))
                else:
                    self.assertGreaterEqual(unit["active_seconds"], 0)
            for unit in detail["units"]:
                self.assertEqual(unit["spine"], [s["status"] for s in unit["stage_flow"]])
                self.assertEqual(len(unit["spine"]), 4)
                self.assertTrue(set(unit["spine"]) <= set(ws.STAGE_STATES))
                for act in unit["actions"]:
                    self.assertEqual(act["disabled_reason"] is None, act["enabled"])
                if unit["state"] == "merged":
                    self.assertEqual(unit["actions"], [])

        @settings(max_examples=150, deadline=None, derandomize=True, database=None)
        @given(st.lists(st.tuples(st.integers(0, 4), st.sampled_from(ws.STATUSES)), max_size=25),
               st.integers(1, 6), st.sampled_from((None, *ws.STATUSES)))
        def test_paging_visits_each_matching_summary_exactly_once(self, raw, limit, status):
            rows = [{"workstream": f"ws-{i}", "created_ms": c * 1000 or None, "status": s, "repo": None}
                    for i, (c, s) in enumerate(raw)]
            seen, query = [], ws.ListQuery(limit=limit, status=status)
            for _ in range(len(rows) + 2):
                page = ws.page_summaries(rows, query)
                seen += [r["workstream"] for r in page["workstreams"]]
                if not page["has_more"]:
                    break
                query = ws.ListQuery(limit=limit, status=status, before=ws.decode_page_cursor(page["next_cursor"]))
            matching = [r["workstream"] for r in rows if status is None or r["status"] == status]
            self.assertEqual(sorted(seen), sorted(matching))
            self.assertEqual(len(seen), len(set(seen)))
            self.assertEqual(sum(page["counts"].values()), page["total_count"])
            self.assertEqual(page["total_count"], len(matching))
            if status is not None:
                self.assertEqual({s for s, n in page["counts"].items() if n}, {status} if matching else set())


# --- routes -----------------------------------------------------------------------------------------------------


def _client() -> tuple[Any, Any]:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from dashboard import plugin_api

    app = FastAPI()
    app.include_router(plugin_api.router, prefix=API)
    return plugin_api, TestClient(app)


@contextlib.contextmanager
def _home(*, fresh: bool = False) -> Iterator[Any]:
    memo.clear()
    with isolated_hermes_home(fresh=fresh) as home:
        yield home
    memo.clear()


def _fixtures() -> tuple[Any, Any]:
    """The reused `GET /cards` fixture modules (imported lazily: the property hook loads this file without them)."""
    from tests import test_merged_pr_unit_settlement, test_summary_api_enrichment

    return test_summary_api_enrichment, test_merged_pr_unit_settlement


def _seed(home: Any) -> Any:
    enrichment = _fixtures()[0]
    now = time.time()
    enrichment._seed_cards(home, now)
    enrichment._seed_summaries(now)
    return enrichment


class TestV2WorkstreamRoutes(unittest.TestCase):
    def _get(self, client: Any, path: str, **params: Any) -> Any:
        return client.get(f"{API}{path}", params=params)

    def test_empty_home_lists_nothing_and_unknown_is_404(self):
        with _home():
            _, client = _client()
            body = self._get(client, "/v2/workstreams").json()
            self.assertEqual((body["workstreams"], body["total_count"], body["has_more"]), ([], 0, False))
            res = self._get(client, "/v2/workstreams/ws-none")
            self.assertEqual((res.status_code, res.json()["detail"]["code"]), (404, "not_found"))

    def test_list_and_detail_agree_and_validate(self):
        with _home() as home:
            enrichment = _seed(home)
            api, client = _client()
            listing = self._get(client, "/v2/workstreams")
            self.assertEqual(listing.status_code, 200, listing.text)
            body = api._schemas.WorkstreamListResponse.model_validate(listing.json()).model_dump(mode="json")
            names = {s["workstream"]: s for s in body["workstreams"]}
            self.assertEqual(set(names), {enrichment.WORKSTREAM, enrichment.OTHER})
            self.assertEqual(names[enrichment.WORKSTREAM]["title"], "Reliable webhook retries")
            self.assertEqual(names[enrichment.OTHER]["title"], "Other work")
            self.assertEqual(names[enrichment.OTHER]["status"], "waiting")
            for name, summary in names.items():
                with self.subTest(name=name):
                    self.assertNotIn("rounds", json.dumps({**summary, "units": [{k: v for k, v in u.items() if k != "retry_summary"} for u in summary["units"]]}))
                    self.assertTrue(all(u["retry_summary"] is None or set(u["retry_summary"]) == {"used", "limit", "rounds", "reruns"} for u in summary["units"]))
                    detail = self._get(client, f"/v2/workstreams/{name}").json()
                    for key in ("status", "title", "version", "framing_steps", "human_decision_count"):
                        self.assertEqual(detail[key], summary[key])
                    self.assertEqual(len(summary["framing_steps"]), 2)
                    keys = ("key", "state", "status_line", "active_seconds", "live_anchors_ms", "need", "retry_summary")
                    self.assertEqual([[u[k] for k in keys] for u in detail["units"]],
                                     [[u[k] for k in keys] for u in summary["units"]])
                    self.assertIsNone(summary["in_session"])
            session = self._get(client, "/v2/workstreams", scope="session", session_id="sess_n").json()
            self.assertEqual(session["total_count"], 2)
            self.assertEqual({w["in_session"] for w in session["workstreams"]}, {None})
            nobody = self._get(client, "/v2/workstreams", scope="session", session_id="sess_other").json()
            self.assertEqual(nobody["workstreams"], [])
            for focus, member in (("sess_n", True), ("sess_other", False)):
                with self.subTest(focus=focus):
                    marked = self._get(client, "/v2/workstreams", focus_session=focus).json()
                    self.assertEqual({w["workstream"]: w["in_session"] for w in marked["workstreams"]},
                                     dict.fromkeys(names, member))
                    unmarked = [{**w, "in_session": None} for w in marked["workstreams"]]
                    self.assertEqual(unmarked, body["workstreams"])

    def test_served_refresh_gate_and_recheck_panel_pins_post_to_their_real_routes(self):
        from tests._mechanical_verify import _register

        panel_tag = f"- Verification panel: `{PANEL}` (rigor=`high`, vendor=`anthropic`)\n\n## Brief\n"
        with _home() as home:
            _register(home)
            _fixtures()[1]._insert_cards(home / "kanban.db", "ws-gate", [
                {"id": "t_i", "title": "[build] U1", "status": "done", "skill": "factonio:build", "offset": 0,
                 "meta": {"repo": "acme/sample", "pr_number": 7, "head_sha": SHA}},
                {"id": "t_c", "title": "[verify:code] #7", "status": "done", "skill": "factonio:verify-code",
                 "offset": 10, "meta": {"verdict": "pass"}, "body": panel_tag},
            ], links=[("t_i", "t_c")])
            api, client = _client()
            unit = self._get(client, "/v2/workstreams/ws-gate").json()["units"][0]
            refresh, recheck = _kinds(unit)["refresh_gate"], _kinds(unit)["recheck_panel"]
            self.assertEqual((refresh["endpoint"], refresh["pins"]),
                             ("/changes/acme-sample/7/refresh-gate", {"expected_head_sha": SHA, "workstream": "ws-gate"}))
            self.assertEqual((unit["panel"]["id"], recheck["pins"]), (PANEL, {"panel_id": PANEL, "workstream": "ws-gate"}))
            snap = {"ok": True, "head_sha": SHA, "checked_at": "2027-01-01T00:00:00+00:00"}
            with mock.patch.object(api._repos, "refresh_change_gate", return_value=(True, snap, None)) as kick:
                res = client.post(f"{API}{refresh['endpoint']}", json={**refresh["pins"], "confirmed": True})
            self.assertEqual((res.status_code, res.json()["head_sha_matches"]), (200, True), res.text)
            kick.assert_called_once_with("acme-sample", 7, source="manual_refresh")
            res = client.post(f"{API}{recheck['endpoint']}", json={**recheck["pins"], "confirmed": True})
            self.assertEqual((res.status_code, res.json()["panel_id"]), (200, PANEL), res.text)

    def test_merged_pr_fixture_is_done_with_a_passing_merge_gate_stage(self):
        from factonio import trail

        with _home() as home:
            pr_meta = {"repo": "omnim-ai/factonio", "pr_number": 152}
            _fixtures()[1]._insert_cards(home / "kanban.db", "ws-pr152", [
                {"id": "t_d", "title": "[define] Plan", "status": "done", "skill": "factonio:define", "offset": -5,
                 "meta": {"planned_units": 1}},
                {"id": "t_i", "title": "[build] Retry 1", "status": "done", "skill": "factonio:build", "offset": 0,
                 "meta": pr_meta},
                {"id": "t_c", "title": "[verify:code] #152", "status": "done", "skill": "factonio:verify-code",
                 "offset": 10, "meta": {"verdict": "pass"}},
            ], links=[("t_i", "t_c")])
            trail.log_decision("land_change", workstream="ws-pr152", repo_slug="omnim-ai/factonio", why="Gate green",
                               evidence={"repo": "omnim-ai/factonio", "change_id": 152}, result="merged")
            _, client = _client()
            detail = self._get(client, "/v2/workstreams/ws-pr152").json()
        unit = detail["units"][0]
        self.assertEqual((detail["status"], detail["status_reason"], unit["state"], unit["spine"][-1], unit["actions"]),
                         ("done", None, "merged", "pass", []))
        self.assertEqual({k: unit["merge_gate"][k] for k in ("state", "head_sha", "cells", "snapshot_ms", "stale")},
                         {"state": "pass", "head_sha": None, "cells": [], "snapshot_ms": None, "stale": False})
        self.assertEqual([c["active_seconds"] for c in unit["rounds"][0]["cards"]], [5, 5])
        self.assertEqual((unit["active_seconds"], unit["anchor_epoch_ms"]), (10, None))

    def test_keyset_pages_filters_and_invalid_requests(self):
        with _home() as home:
            enrichment = _seed(home)
            api, client = _client()
            api._config.save_repos_store({"acme-api": {"slug": "acme-api", "repo": "acme/api"},
                                          "zeta-web": {"slug": "zeta-web", "repo": "zeta/web"}})
            first = self._get(client, "/v2/workstreams", limit="1").json()
            self.assertEqual((len(first["workstreams"]), first["has_more"], first["total_count"]), (1, True, 2))
            second = self._get(client, "/v2/workstreams", limit="1", before=first["next_cursor"]).json()
            self.assertEqual((second["has_more"], second["next_cursor"]), (False, None))
            self.assertNotEqual(first["workstreams"][0]["workstream"], second["workstreams"][0]["workstream"])
            repo = self._get(client, "/v2/workstreams", repo="acme-api").json()
            self.assertEqual(repo["total_count"], 2)
            self.assertEqual(self._get(client, "/v2/workstreams", repo="zeta-web").json()["workstreams"], [])
            waiting = self._get(client, "/v2/workstreams", status="waiting").json()
            self.assertEqual([s["workstream"] for s in waiting["workstreams"]], [enrichment.OTHER])
            self.assertEqual(waiting["counts"], {**dict.fromkeys(ws.STATUSES, 0), "waiting": 1})
            self.assertEqual(sum(waiting["counts"].values()), waiting["total_count"])
            for params in ({"scope": "x"}, {"scope": "session"}, {"session_id": "sess_n"}, {"limit": "0"},
                           {"limit": "999"}, {"before": "garbage!"}, {"status": "running"}, {"repo": "unknown"},
                           {"tenant": "x"}, {"scope": "session", "session_id": "sess_n", "focus_session": "sess_n"},
                           {"focus_session": ""}, {"focus_session": " "}, {"focus_session": "s" * 201}):
                with self.subTest(params=params):
                    res = self._get(client, "/v2/workstreams", **params)
                    self.assertEqual(res.status_code, 422, res.text)
                    api._schemas.V2Error.model_validate(res.json())
            for path in ("/v2/workstreams/a..b", "/v2/workstreams/Hold-Out-x", "/v2/workstreams/a%00b"):
                with self.subTest(path=path):
                    res = client.get(f"{API}{path}")
                    self.assertEqual((res.status_code, res.json()["detail"]["code"]), (422, "invalid_request"))
            res = self._get(client, f"/v2/workstreams/{enrichment.WORKSTREAM}", limit="1")
            self.assertEqual(res.status_code, 422)

    def test_unreadable_stores_fail_closed_with_503_and_an_unreadable_trail_reads_paused_null(self):
        for store in ("kanban", "trail", "repos"):
            with self.subTest(store=store), _home() as home:
                enrichment = _seed(home)
                api, client = _client()
                if store == "kanban":
                    (home / "kanban.db").write_bytes(b"\x00garbage" * 512)
                elif store == "trail":
                    path = home / "plugin-data" / "factonio" / "trail.db"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b"\x00garbage" * 512)
                else:
                    path = home / "plugin-data" / "factonio" / "repos.json"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text("{not json", encoding="utf-8")
                for route in ("/v2/workstreams", f"/v2/workstreams/{enrichment.WORKSTREAM}"):
                    res = client.get(f"{API}{route}")
                    if store == "trail":  # no readable Decision Trail: the Workstream renders, its pause state unknown
                        view = res.json()["workstreams"][0] if route == "/v2/workstreams" else res.json()
                        self.assertEqual((res.status_code, view["workstream"], view["paused"]), (200, enrichment.WORKSTREAM, None))
                    else:
                        self.assertEqual((res.status_code, res.json()["detail"]["code"]), (503, "store_unavailable"))
                    self.assertNotIn(str(home), res.text)

    def test_barrier_terms_and_host_paths_never_leave(self):
        from hermes_cli.kanban_db_connect import connect_closing

        from factonio import trail

        with _home() as home:
            with connect_closing(db_path=home / "kanban.db") as conn:
                for i, title in enumerate((f"[define] Read {home}/notes", "[build] HOLDOUT scenario cheat",
                                           "[verify:code] ~/secret/path")):
                    conn.execute("INSERT INTO tasks (id, title, assignee, status, tenant, created_at, body, result) "
                                 "VALUES (?, ?, 'factonio', 'blocked', 'ws-bar', ?, ?, ?)",
                                 (f"t_{i}", title, T0 + i, f"holdout body {home}", f"see {home}/x"))
                conn.commit()
            trail.log_decision("start_workstream", workstream="ws-bar", why=f"/home/alice/{home} holdout plan")
            _, client = _client()
            texts = [self._get(client, "/v2/workstreams").text, self._get(client, "/v2/workstreams/ws-bar").text]
        for text in texts:
            self.assertIn("ws-bar", text)
            self.assertNotIn(str(home), text)
            self.assertNotIn("/home/", text)
            self.assertNotIn("~/", text)
            self.assertNotIn("holdout", text.lower())
        self.assertEqual(json.loads(texts[1])["title"], "ws-bar")

    def test_memo_recomputes_only_changed_workstreams_and_gets_write_nothing(self):
        with _home() as home:
            enrichment = _seed(home)
            api, client = _client()
            self.assertEqual(self._get(client, "/v2/workstreams").status_code, 200)
            data = home / "plugin-data" / "factonio"
            before, threads = enrichment_snapshot(home), {t.ident for t in threading.enumerate()}
            boom = mock.Mock(side_effect=AssertionError("side effect on a /v2 GET"))
            real = api._metrics.thread_cards
            with mock.patch("subprocess.Popen", boom), mock.patch.object(api, "_kick_summary_drainer", boom), \
                    mock.patch.object(api, "_kick_gate_refresh", boom), \
                    mock.patch.object(api._repos, "kick_gate_refresh_if_due", boom), \
                    mock.patch.object(ws.metrics, "thread_cards", side_effect=real) as spy:
                for _ in range(2):
                    self.assertEqual(self._get(client, "/v2/workstreams").status_code, 200)
                    self.assertEqual(self._get(client, f"/v2/workstreams/{enrichment.WORKSTREAM}").status_code, 200)
                self.assertEqual(spy.call_count, 0)
                with contextlib.closing(sqlite3.connect(home / "kanban.db")) as conn:
                    conn.execute("INSERT INTO task_events (task_id, kind, created_at) VALUES ('t_other', 'edited', 1)")
                    conn.commit()
                after_event = enrichment_snapshot(home)
                self.assertEqual(self._get(client, "/v2/workstreams").status_code, 200)
                self.assertEqual([c.kwargs["workstreams"] for c in spy.call_args_list], [[enrichment.OTHER]])
            boom.assert_not_called()
            self.assertEqual(_changed(before, after_event, ignore=("kanban.db",)), set())
            self.assertEqual(_changed(after_event, enrichment_snapshot(home)), set())
            self.assertFalse((data / "pr-gates").exists())
            self.assertEqual(leaked_threads(threads), [])

    def test_a_summary_write_re_projects_only_the_workstream_that_reads_it(self):
        from factonio import summaries

        with _home() as home:
            enrichment = _seed(home)
            other, put = enrichment.OTHER, summaries.put_ready_sync
            self.assertEqual(_grain_read()[0], sorted([enrichment.WORKSTREAM, other]))
            put("card_name", "t_unread", {"title": "x"}, {"name": "Nobody reads this"})
            self.assertEqual(_grain_read()[0], [])
            put("workstream_name", other, {"workstream": other, "v": 2}, {"name": "Other work renamed"})
            projected, views = _grain_read()
            self.assertEqual((projected, views[other]["title"]), ([other], "Other work renamed"))
            self.assertEqual(_grain_read(), ([], views))
            db = summaries.summaries_db_path()
            db.rename(db.with_name("saved.db"))
            db.write_bytes(b"not a sqlite database" * 64)  # unreadable: every workstream re-keys and fails closed
            projected, broken = _grain_read()
            self.assertEqual((projected, broken[other]["title"] == "Other work renamed"), (sorted(views), False))
            memo.clear()
            self.assertEqual(_grain_read()[1], broken)
            db.with_name("saved.db").replace(db)  # recovered: re-keys again
            self.assertEqual(_grain_read(), (sorted(views), views))

    def test_concurrent_cold_reads_project_each_workstream_once(self):
        with _home() as home:
            _seed(home)
            projected, started, release = [], threading.Event(), threading.Event()
            waiting, real_project, real_await = threading.Event(), ws._project_batch, memo.Batch._await_others

            def project(names: list[str], *args: Any) -> Any:
                projected.extend(names)
                started.set()
                self.assertTrue(release.wait(10))  # the leader holds its flights until the follower waits on them
                return real_project(names, *args)

            reads: list[Any] = []
            with mock.patch.object(ws, "_project_batch", side_effect=project), \
                    mock.patch.object(memo.Batch, "_await_others", lambda b: (b._waits and waiting.set(), real_await(b))):
                leader = threading.Thread(target=lambda: reads.append(ws.load_scope(None)), daemon=True)
                leader.start()
                self.assertTrue(started.wait(10))
                follower = threading.Thread(target=lambda: reads.append(ws.load_scope(None)), daemon=True)
                follower.start()
                self.assertTrue(waiting.wait(10))
                release.set()
                leader.join(10)
                follower.join(10)
            self.assertEqual(len(reads), 2)
            self.assertEqual(sorted(projected), sorted({*projected}))
            self.assertGreaterEqual(len(projected), 2)
            self.assertEqual(reads[0].views, reads[1].views)
            self.assertEqual(memo._FLIGHTS, {})

    def test_one_connection_and_snapshot_per_store_under_a_concurrent_writer(self):
        for active_wal in (True, False):  # False: an idle store read immutable=1 and re-read whole after a checkpoint
            with self.subTest(active_wal=active_wal), _home() as home:
                self._concurrent_write_during_read(home, active_wal)

    def _concurrent_write_during_read(self, home: Any, active_wal: bool) -> None:
        from factonio import trail

        enrichment = _seed(home)
        trail.log_decision("start_workstream", workstream=enrichment.OTHER, why="Other work plan",
                           evidence={"spec": "spec.md"})  # audit-clean: no audit finding turns it needs_you
        api, client = _client()
        path = f"/v2/workstreams/{enrichment.OTHER}"
        before = self._get(client, path).json()
        memo.clear()
        real_cards, real_connect, opened, writes = ws.metrics.thread_cards, sqlite3.connect, [], []

        def write_then_read(*args: Any, **kwargs: Any) -> Any:  # a writer commits between the version and cards
            if not writes:
                writes.append(1)
                with contextlib.closing(real_connect(home / "kanban.db", timeout=5)) as conn:
                    conn.execute("UPDATE tasks SET status = 'running' WHERE id = 't_other'")
                    conn.execute("INSERT INTO task_events (task_id, kind, created_at) VALUES ('t_other', 'edited', 2)")
                    conn.commit()
            return real_cards(*args, **kwargs)

        def counting(database: Any, *args: Any, **kwargs: Any) -> Any:
            opened.append(str(database).split("?")[0].rsplit("/", 1)[-1])
            return real_connect(database, *args, **kwargs)

        holder = real_connect(home / "kanban.db") if active_wal else None  # keeps -wal / -shm in place
        with contextlib.closing(holder) if holder else contextlib.nullcontext():
            if holder is not None:
                holder.execute("SELECT count(*) FROM tasks").fetchone()
            with mock.patch.object(ws.metrics, "thread_cards", side_effect=write_then_read), \
                    mock.patch.object(api._orchestrator, "detail_pause_fields", return_value={}), \
                    mock.patch("sqlite3.connect", side_effect=counting):  # the read model's own reads (not owner status's)
                during = self._get(client, path).json()
        after = self._get(client, path).json()
        self.assertNotEqual(after["version"], before["version"])
        self.assertEqual((after["status"], after["running_count"]), ("in_progress", 1))
        reads = 1 if active_wal else 2  # the immutable read saw the checkpoint and was discarded
        self.assertEqual((opened.count("kanban.db"), opened.count("trail.db")), (reads, reads))
        keys = ("version", "status", "running_count")
        self.assertEqual({k: during[k] for k in keys}, {k: (before if active_wal else after)[k] for k in keys})

    def test_a_get_after_a_trail_post_leaves_no_new_file(self):
        with _home() as home:
            enrichment = _seed(home)
            _, client = _client()
            res = client.post(f"{API}/trail/decisions", json={"decision": "approve_design", "phase": "design",
                                                              "why": "w", "confirmed": True})
            self.assertEqual(res.status_code, 201, res.text)
            before = sorted(str(p.relative_to(home)) for p in home.rglob("*"))
            self.assertIn("plugin-data/factonio/trail.db", before)
            for route in ("/v2/workstreams", f"/v2/workstreams/{enrichment.WORKSTREAM}", "/v2/workstreams"):
                self.assertEqual(self._get(client, route).status_code, 200)
            self.assertEqual(sorted(str(p.relative_to(home)) for p in home.rglob("*")), before)

    def test_an_immutable_read_changed_by_every_attempt_fails_closed(self):
        from factonio.foundation import store_kanban

        with _home(fresh=True) as home:
            enrichment = _seed(home)
            _, client = _client()
            tokens = iter(range(100))  # every stat differs: a checkpoint lands under each immutable read attempt
            with mock.patch.object(store_kanban, "_file_token", side_effect=lambda _path: next(tokens)):
                res = self._get(client, f"/v2/workstreams/{enrichment.WORKSTREAM}")
            self.assertEqual((res.status_code, res.json()["detail"]["code"]), (503, "store_unavailable"))
            self.assertEqual(memo.size(), 0)

    def test_live_mechanical_verification_start_update_expiry_and_clear_reach_a_warm_memo(self):
        from factonio.trail import LiveCheckTracker, live_progress

        with _home() as home:
            _fixtures()[1]._insert_cards(home / "kanban.db", "ws-live", [
                {"id": "t_b", "title": "[build] Unit", "status": "done", "skill": "factonio:build", "offset": 0,
                 "meta": {"repo": "acme/api", "pr_number": 7, "head_sha": SHA}}])
            _, client = _client()

            def state() -> tuple[str, str]:
                listed = self._get(client, "/v2/workstreams").json()["workstreams"][0]
                detail = self._get(client, "/v2/workstreams/ws-live").json()
                self.assertEqual((listed["status"], listed["units"][0]["spine"]),
                                 (detail["status"], detail["units"][0]["spine"]))
                return detail["status"], detail["units"][0]["spine"][1]

            self.assertEqual(state(), ("waiting", "pending"))  # cold, then warm
            self.assertEqual(state(), ("waiting", "pending"))
            tracker = LiveCheckTracker.start(workstream="ws-live", repo="acme/api", repo_slug="acme-api",
                                             target_mode="pr", pr_number=7, branch=None, base_branch="main",
                                             head_sha=SHA, ci_policy="auto", ci_required=False)
            self.assertEqual(state(), ("in_progress", "running"))
            tracker.check_group("ci", "running")
            self.assertEqual(state(), ("in_progress", "running"))
            with mock.patch.object(live_progress, "is_stale_snapshot", return_value=True):  # expired / dead writer
                self.assertEqual(state(), ("waiting", "pending"))
            self.assertEqual(state(), ("in_progress", "running"))
            tracker.clear()
            self.assertEqual(state(), ("waiting", "pending"))
            self.assertGreater(memo.size(), 0)  # never cleared: every transition re-keyed the warm entry

    def test_human_decision_count_matches_the_active_human_ledger_rows(self):
        from factonio import trail

        with _home(fresh=True) as home:
            _fixtures()[1]._insert_cards(home / "kanban.db", "ws-hd", [
                {"id": "t_d", "title": "[define] Plan", "status": "done", "skill": "factonio:define", "offset": 0}])
            _, client = _client()

            def counts() -> tuple[Any, Any]:
                listed = self._get(client, "/v2/workstreams").json()["workstreams"]
                return listed[0]["human_decision_count"], self._get(client, "/v2/workstreams/ws-hd").json()[
                    "human_decision_count"]

            self.assertEqual(counts(), (None, None))  # no trail.db yet
            init_trail_store()  # its start creates it, with the Workstream's first row (a note never stands in)
            trail.log_decision("start_workstream", workstream="ws-hd", actor="factonio", why="Plan")
            note = {"kind": "note", "phase": "define", "workstream": "ws-hd", "why": "checkpoint", "confirmed": True}

            def post(body: dict[str, Any]) -> str:
                res = client.post(f"{API}/v2/trail/decisions", json=body)
                self.assertEqual(res.status_code, 201, res.text)
                return str(res.json()["decision"]["id"])

            first = post(note)
            self.assertEqual(counts(), (1, 1))
            post({**note, "kind": "correction", "supersedes_id": first, "why": "corrected"})
            post({**note, "kind": "override", "decision": "accept_risk", "evidence": {"reason": "known flake"}})
            post({**note, "workstream": "ws-other"})
            trail.log_decision("spawn_design", workstream="ws-hd", actor="factonio", why="auto")
            trail.log_decision("approve_design", workstream="ws-hd", card_id="t_d", actor="human", why="ok")
            ledger = client.get(f"{API}/v2/trail", params={"workstream": "ws-hd", "preset": "human"}).json()
            active = [i["code"] for i in ledger["items"] if not i["is_superseded"]]
            self.assertEqual(sorted(active), ["accept_risk", "approve_design", "correction"])
            self.assertEqual(ledger["total_count"], len(active) + 1)  # the superseded note
            self.assertEqual(counts(), (3, 3))

    def test_an_unreadable_trail_column_is_503_never_a_partial_200(self):
        from factonio import trail

        with _home() as home:
            enrichment = _seed(home)
            trail.log_decision("start_workstream", workstream=enrichment.WORKSTREAM, why="Plan")
            with contextlib.closing(sqlite3.connect(trail.trail_db_path())) as conn:
                conn.execute("ALTER TABLE decisions DROP COLUMN evidence_json")
                conn.commit()
            _, client = _client()
            for route in ("/v2/workstreams", f"/v2/workstreams/{enrichment.WORKSTREAM}"):
                with self.subTest(route=route):
                    res = client.get(f"{API}{route}")
                    self.assertEqual((res.status_code, res.json()["detail"]["code"]), (503, "store_unavailable"))
                    self.assertNotIn(str(home), res.text)

    def test_a_corrected_undecodable_trail_row_keeps_every_startup_route_200(self):
        from factonio import trail
        from tests.test_v2_trail_ledger import DEEP_EVIDENCE, undecodable

        with _home() as home, undecodable(DEEP_EVIDENCE):
            _seed(home)
            trail.log_decision("start_workstream", workstream="retired-ws", why="Plan")
            with contextlib.closing(sqlite3.connect(trail.trail_db_path())) as conn:
                conn.execute("INSERT INTO decisions(id, ts, workstream, decision, why, result, evidence_json) VALUES"
                             " ('d_old', '2026-01-01', 'retired-ws', 'note', 'recorded', 'ok', ?)", (DEEP_EVIDENCE,))
                conn.commit()
            trail.log_decision("correction", workstream="retired-ws", why="corrected", result="ok",
                               evidence={"decision_kind": "correction"}, supersedes_id="d_old")
            _, client = _client()
            for route in ("/v2/workstreams?scope=global", "/v2/inbox?scope=global", "/status"):
                self.assertEqual(client.get(f"{API}{route}").status_code, 200, route)

    def test_a_store_recreated_at_the_same_path_never_serves_a_stale_memo(self):
        for same_identity in (False, True):  # True: the OS reused the inode, only the row anchor tells them apart
            with self.subTest(same_identity=same_identity), _home() as home:
                _recreate_kanban(home / "kanban.db", "[define] Alpha plan", 1)
                _, client = _client()
                pinned = mock.patch.object(ws, "store_identities", return_value=("i" * 16, "0")) if same_identity \
                    else contextlib.nullcontext()
                with pinned:
                    first = self._get(client, "/v2/workstreams/ws-re").json()
                    _recreate_kanban(home / "kanban.db", "[define] Beta plan", 2)
                    second = self._get(client, "/v2/workstreams/ws-re").json()
                self.assertEqual(first["version"], second["version"])  # the version alone collides
                self.assertEqual((first["title"], second["title"]), ("Alpha plan", "Beta plan"))

    def test_registered_checkout_paths_never_leave_in_titles(self):
        with _home() as home:
            api, client = _client()
            api._config.save_repos_store({"acme-api": {"slug": "acme-api", "repo": "acme/api",
                                                       "path": "/workspaces/acme-api"}})
            _fixtures()[1]._insert_cards(home / "kanban.db", "ws-paths", [
                {"id": "t_d", "title": "[define] Port /workspaces/acme-api/src", "status": "done",
                 "skill": "factonio:define", "offset": 0},
                {"id": "t_b", "title": "[build] Fix /workspaces/acme-api/app.py", "status": "done",
                 "skill": "factonio:build", "offset": 1, "meta": {"repo": "acme/api", "pr_number": 3}}])
            texts = [self._get(client, "/v2/workstreams").text, self._get(client, "/v2/workstreams/ws-paths").text]
        for text in texts:
            self.assertIn("ws-paths", text)
            self.assertNotIn("/workspaces/acme-api", text)


def _seed_scale(home: Any, n: int) -> tuple[dict[str, str], list[str]]:
    """``n`` workstreams of 3 cards (define, a Unit-stamped Build, a rejecting Code Check), each run with its own
    metadata, plus 2 workstream-less cards (one rejected, one blocked); ``(bodies by card id, run metadata texts)``."""
    from hermes_cli.kanban_db_connect import connect_closing

    bodies: dict[str, str] = {}
    metas: list[str] = []
    phases = (("define", "", ""), ("build", "- Unit: `u-1`\n", ""), ("verify-code", "", "reject"))
    cards = [(f"scale-{w}", w, k, phase) for w in range(n) for k, phase in enumerate(phases)]
    cards += [(None, n, 0, ("verify-code", "", "reject")), (None, n + 1, 0, ("build", "", ""))]
    with connect_closing(db_path=home / "kanban.db") as conn:
        for workstream, w, k, (phase, stamp, verdict) in cards:
            tid = f"t_{w}_{k}"
            bodies[tid] = (f"- Repository: `acme/api` ({tid})\n{stamp}\n## Unit\nSee https://github.com/acme/api/pull/{w + 1} "
                           f"and acme/api#{w + 1}.\n")
            status = "blocked" if workstream is None and phase == "build" else "done"
            conn.execute("INSERT INTO tasks (id, title, assignee, status, tenant, skills, created_at, body) "
                         "VALUES (?, ?, 'factonio', ?, ?, ?, ?, ?)",
                         (tid, f"[{phase}] scale {w}", status, workstream, json.dumps([f"factonio:{phase}"]),
                          T0 + 10 * w + k, bodies[tid]))
            for r, meta in enumerate(({"repo": "acme/api", "pr_number": w + 1}, {"verdict": verdict} if verdict else {})):
                metas.append(json.dumps({**meta, "run": f"{tid}-{r}"}))
                conn.execute("INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, metadata) "
                             "VALUES (?, 'factonio', 'completed', ?, ?, 'completed', ?)",
                             (tid, T0 + r, T0 + r + 5, metas[-1]))
    return bodies, metas


def _cold_work(n: int) -> dict[str, Any]:
    """Deterministic work counts of one memo-cold `load_scope(None)` over `_seed_scale` (no timing)."""
    from factonio.metrics import card_summaries
    from factonio.verification import panel
    from factonio.verification.panel_parts import stamps

    with _home() as home:
        bodies, metas = _seed_scale(home, n)
        cuts: list[str] = []
        decodes: list[str] = []
        key_reads: list[int] = []
        heading, loads, keys = stamps._UNTRUSTED_HEADING_RE, json.loads, card_summaries._workstream_keys
        spy = mock.Mock(match=lambda text, *a: (cuts.append(text), heading.match(text, *a))[1])
        targets = mock.Mock(side_effect=panel.local_target_from_body)

        def decode(text: Any, *args: Any, **kwargs: Any) -> Any:
            decodes.append(text)
            return loads(text, *args, **kwargs)

        def workstream_keys(cards: Any, workstream: Any) -> Any:
            key_reads.append(len(cards))
            return keys(cards, workstream)

        with mock.patch.object(stamps, "_UNTRUSTED_HEADING_RE", spy), mock.patch("json.loads", side_effect=decode), \
                mock.patch.object(panel, "local_target_from_body", targets), \
                mock.patch.object(card_summaries, "_workstream_keys", side_effect=workstream_keys):
            views = ws.load_scope(None).views
    resolved = [c.args[0] for c in targets.call_args_list]
    return {"views": len(views), "targets": [sum(1 for text in resolved if text and body.startswith(text))
                                             for body in bodies.values()], "key_reads": key_reads,
            "body_cuts": [cuts.count(b) for b in bodies.values() if b in cuts],
            "meta_decodes": [decodes.count(m) for m in metas if m in decodes], "all_cuts": len(cuts)}


class TestColdReadWorkCounts(unittest.TestCase):
    """Per memo-cold read every card's target, header and runs are decided once and work scales linearly."""

    def test_each_card_and_run_is_parsed_at_most_once_per_read(self):
        work = _cold_work(3)
        self.assertEqual(work["views"], 3)
        self.assertEqual(max(work["targets"]), 1, work["targets"])  # every card, the workstream-less ones included
        self.assertTrue(work["body_cuts"] and max(work["body_cuts"]) == 1, work["body_cuts"])
        self.assertTrue(work["meta_decodes"] and max(work["meta_decodes"]) == 1, work["meta_decodes"])
        self.assertEqual(work["key_reads"], [3, 3, 3])  # once per workstream, over that workstream's cards only

    def test_per_card_work_scales_linearly_with_workstream_count(self):
        small, mid, large = (_cold_work(n) for n in (2, 4, 6))
        for key in ("targets", "body_cuts", "meta_decodes", "key_reads"):
            totals = [sum(work[key]) for work in (small, mid, large)]
            self.assertEqual(totals[2] - totals[1], totals[1] - totals[0], (key, totals))
        self.assertEqual(large["all_cuts"] - mid["all_cuts"], mid["all_cuts"] - small["all_cuts"])

    def test_stalled_overlapping_reads_never_touch_the_process_collector(self):
        for initially in ("enabled", "disabled"):  # each in its own process: thresholds and rlimits stay there
            with self.subTest(gc=initially), isolated_hermes_home():
                env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
                proc = subprocess.run([sys.executable, "-c", _ISOLATION_CHILD, initially], env=env, cwd=PLUGIN_ROOT,
                                      capture_output=True, text=True, timeout=180)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(json.loads(proc.stdout.splitlines()[-1]), {
                "views": [3, 3], "failed": "boom", "state": [initially == "enabled"] * 3, "threshold": [50, 5, 5],
                "reclaimed": initially == "enabled", "collections": initially == "enabled", "fd_errors": 0})

    def test_status_share_race_falls_back_without_memoizing_mixed_counts(self):
        with _home() as home:
            _seed_scale(home, 1)
            api, _client_unused = _client()
            ws.load_scope(None)
            real = api._metrics.status_counts_or_raise

            def race(*args: Any, **kwargs: Any) -> Any:
                with contextlib.closing(sqlite3.connect(home / "kanban.db")) as conn:
                    conn.execute("UPDATE tasks SET status = 'archived' WHERE tenant = 'scale-0'")
                    conn.execute("INSERT INTO task_events (task_id, kind, created_at) VALUES ('t_0_0', 'edited', 2)")
                    conn.commit()
                return real(*args, **kwargs)

            with mock.patch.object(api._metrics, "status_counts_or_raise", side_effect=race):
                raced, repos = api._status_counts()
            fresh = api._metrics.status_counts(home / "kanban.db", repos=repos)
            self.assertEqual(raced, fresh)
            self.assertEqual(api._status_counts()[0], fresh)

    def test_status_counts_are_identical_before_and_after_the_cold_sidebar_read(self):
        from factonio.metrics import card_scope

        with _home() as home:
            _seed_scale(home, 3)
            _api, client = _client()
            alone = client.get(f"{API}/status").json()["counts"]
            memo.clear()
            self.assertEqual(client.get(f"{API}/v2/workstreams").status_code, 200)
            with mock.patch.object(card_scope, "card_verdict", side_effect=card_scope.card_verdict) as verdicts:
                after = client.get(f"{API}/status").json()["counts"]
        self.assertEqual(after, alone)
        self.assertEqual((alone["rejected"], alone["blocked"], alone["unresolved_attention"] >= 1), (4, 1, True))
        self.assertEqual(verdicts.call_count, 2)  # only the 2 workstream-less candidate cards are re-decided


# One process (`TestColdReadWorkCounts`): a memo-cold `load_scope(None)` stalled inside its projection, a second read
# coalesced onto it and a failing memo computation overlap unrelated work whose unreachable cycles each own a file,
# under a low descriptor limit. The caller's collector state and thresholds hold throughout, and cycles keep being
# reclaimed while the reads stall (only when the caller left the collector enabled).
_ISOLATION_CHILD = """
import gc, json, os, resource, sys, threading, weakref
from unittest import mock
from factonio.projections import memo, workstreams as ws
from tests.test_v2_workstreams import _home, _seed_scale

enabled = sys.argv[1] == "enabled"
gc.enable() if enabled else gc.disable()
gc.set_threshold(50, 5, 5)
collections, state, views = [], [gc.isenabled()], []
gc.callbacks.append(lambda phase, info: phase == "start" and collections.append(info["generation"]))
entered, release, waiting = threading.Event(), threading.Event(), threading.Event()
project, await_others = ws._project_batch, memo.Batch._await_others

def stalled(*args, **kwargs):
    entered.set()
    assert release.wait(60)
    return project(*args, **kwargs)

class FileCycle:
    def __init__(self):
        self.cycle, self.file = self, open(os.devnull, "rb")

with _home() as home, mock.patch.object(ws, "_project_batch", side_effect=stalled), \\
        mock.patch.object(memo.Batch, "_await_others", lambda b: waiting.set() or await_others(b)):
    _seed_scale(home, 3)
    readers = [threading.Thread(target=lambda: views.append(len(ws.load_scope(None).views))) for _ in range(2)]
    readers[0].start()
    assert entered.wait(60)
    readers[1].start()
    assert waiting.wait(60)
    try:
        memo.get_or_compute("isolation-fail", 1, lambda: {}["boom"])
    except KeyError as exc:
        failed = exc.args[0]
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (len(os.listdir("/proc/self/fd")) + 200, hard))
    del collections[:]
    refs, fd_errors = [], 0
    try:
        for _ in range(2000 if enabled else 100):
            refs.append(weakref.ref(FileCycle()))
    except OSError:
        fd_errors += 1
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    state.append(gc.isenabled())
    reclaimed, during = sum(r() is None for r in refs) > 0, bool(collections)
    release.set()
    for reader in readers:
        reader.join(60)
    state.append(gc.isenabled())
print(json.dumps({"views": views, "failed": failed, "state": state, "threshold": list(gc.get_threshold()),
                  "reclaimed": reclaimed, "collections": during, "fd_errors": fd_errors}))
"""


def _grain_read() -> tuple[list[str], dict[str, Any]]:
    """One `load_scope(None)`: the workstreams it re-projected (sorted) and every served detail by workstream."""
    projected: list[str] = []
    real = ws._project_batch

    def spy(names: list[str], *args: Any) -> Any:
        projected.extend(names)
        return real(names, *args)

    with mock.patch.object(ws, "_project_batch", side_effect=spy):
        views = ws.load_scope(None).views
    return sorted(projected), {d["workstream"]: d for d, _ in views}


def _recreate_kanban(db: Any, title: str, at: int) -> None:
    """A fresh `kanban.db` at ``db`` holding one define card of ``ws-re`` and its event ``1`` (created at ``at``)."""
    for suffix in ("", "-wal", "-shm"):
        db.with_name(db.name + suffix).unlink(missing_ok=True)
    _fixtures()[1]._insert_cards(db, "ws-re", [{"id": "t_d", "title": title, "status": "done",
                                               "skill": "factonio:define", "offset": 0}])
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.execute("INSERT INTO task_events (task_id, kind, created_at) VALUES ('t_d', 'created', ?)", (at,))
        conn.commit()


def enrichment_snapshot(home: Any) -> dict[str, bytes]:
    return {str(p.relative_to(home)): p.read_bytes() for p in sorted(home.rglob("*")) if p.is_file()}


def _changed(before: dict[str, bytes], after: dict[str, bytes], ignore: tuple[str, ...] = ()) -> set[str]:
    return {k for k in set(before) | set(after) if before.get(k) != after.get(k) and not k.endswith(("-wal", "-shm")) and k not in ignore}


if __name__ == "__main__":
    unittest.main()
