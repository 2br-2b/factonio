"""`/v2` foundation: canonical taxonomy, `ActionV2` builders, watermark / cursor codec / memo, and the read-only
`GET /v2/meta/taxonomy` and `GET /v2/events` change feed (ETag / 304 / long-poll / reset / 422 / 503)."""

from __future__ import annotations

import base64
import contextlib
import gc
import itertools
import json
import sqlite3
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator
from unittest import mock

from tests._env import PLUGIN_ROOT, init_trail_store, isolated_hermes_home, leaked_threads

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.projections import actions, memo, taxonomy, watermark  # noqa: E402
from factonio.projections import events as feed  # noqa: E402

API = "/api/plugins/factonio"


def _client() -> tuple[Any, Any]:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from dashboard import plugin_api

    app = FastAPI()
    app.include_router(plugin_api.router, prefix=API)
    return plugin_api, TestClient(app)


def _schemas() -> Any:
    from dashboard import plugin_api

    return plugin_api._schemas


@contextlib.contextmanager
def _kanban(home: Path) -> Iterator[sqlite3.Connection]:
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing(db_path=home / "kanban.db") as conn:
        yield conn
        conn.commit()


def _card(home: Path, task_id: str, workstream: str | None) -> None:
    with _kanban(home) as conn:
        conn.execute("INSERT INTO tasks (id, title, assignee, status, tenant, created_at) VALUES (?, ?, 'factonio', "
                     "'ready', ?, ?)", (task_id, f"[build] {task_id}", workstream, int(time.time())))
        conn.execute("INSERT INTO task_events (task_id, kind, created_at) VALUES (?, 'created', ?)",
                     (task_id, int(time.time())))


def _event(home: Path, task_id: str, kind: str) -> None:
    with _kanban(home) as conn:
        conn.execute("INSERT INTO task_events (task_id, kind, created_at) VALUES (?, ?, ?)",
                     (task_id, kind, int(time.time())))


def _decide(client: Any, workstream: str | None = "ws-a") -> None:
    body = {"decision": "note", "phase": "build", "why": "checkpoint", "confirmed": True}
    res = client.post(f"{API}/trail/decisions", json={**body, **({"workstream": workstream} if workstream else {})})
    assert res.status_code == 201, res.text


def _decision_id(client: Any, workstream: str | None, **extra: Any) -> str:
    body = {"decision": "note", "phase": "build", "why": "checkpoint", "confirmed": True, **extra}
    res = client.post(f"{API}/trail/decisions", json={**body, **({"workstream": workstream} if workstream else {})})
    assert res.status_code == 201, res.text
    return str(res.json()["decision"]["id"])


def _snapshot(home: Path) -> dict[str, bytes]:
    return {str(p.relative_to(home)): p.read_bytes() for p in sorted(home.rglob("*")) if p.is_file()}


# --- ActionV2 builders (pure) ---------------------------------------------------------------------------------

SHA = "a" * 40
ITEM = "reply_blocked-0123456789abcdef"


def _all_actions(**disabled: Any) -> list[dict[str, Any]]:
    return [
        actions.land_change_action(repo="acme", change_id=7, expected_head_sha=SHA, method="squash", workstream="ws-a",
                            **disabled),
        actions.publish_change_action(repo="acme", branch="feat", expected_head_sha=SHA, title="Feat", **disabled),
        actions.countersign_action(repo="acme", change_id=7, expected_head_sha=SHA, verify_card_ids=["t_1"], **disabled),
        actions.revoke_countersign_action(repo="acme", change_id=7, countersign_id="d_1", **disabled),
        actions.approve_design_action(workstream="ws-a", card_id="t_d", **disabled),
        actions.request_design_revision_action(workstream="ws-a", **disabled),
        actions.approve_harness_action(slug="acme", expected_digest="f" * 64, **disabled),
        actions.revoke_harness_action(slug="acme", **disabled),
        actions.add_evidence_action(supersedes_id="d_9", phase="build", **disabled),
        actions.refresh_gate_action(slug="acme", change_id=7, expected_head_sha=SHA, workstream="ws-a", **disabled),
        actions.recheck_panel_action(panel_id="vp_0123abcdef", workstream="ws-a", **disabled),
        actions.countersign_specialists_action(repo="acme", change_id=7, expected_head_sha=SHA,
                                               specialist_reviewer_ids=["sdk"], policy_revision="e" * 64,
                                               base_branch="main", **disabled),
    ]


class TestActions(unittest.TestCase):
    def test_every_builder_validates_and_targets_a_route_accepting_its_body(self):
        api, _ = _client()
        routes = {(m, r.path.removeprefix(API)) for r in api.router.routes for m in getattr(r, "methods", ())}
        allowed = {"/land-change": api._LAND_FIELDS, "/publish-change": api._PUBLISH_FIELDS,
                   "/countersign": api._COUNTERSIGN_FIELDS, "/trail/decisions": api._HUMAN_DECISION_FIELDS,
                   "/v2/trail/decisions": api._V2_DECISION_FIELDS,
                   "/repos/acme/harness/approve": ("confirmed", "expected_digest", "revoke"),
                   "/changes/acme/7/refresh-gate": api._REFRESH_GATE_FIELDS, "/panels/evaluate": api._PANEL_EVALUATE_FIELDS,
                   f"/v2/inbox/{ITEM}/recheck": actions.RECHECK_BLOCKER_BODY}
        built = [*_all_actions(), actions.recheck_blocker_action(item_id=ITEM)]
        self.assertEqual([a["kind"] for a in built], list(actions.ACTION_KINDS))
        for act in built:
            with self.subTest(kind=act["kind"]):
                _schemas().ActionV2.model_validate(act)
                self.assertEqual((act["enabled"], act["disabled_reason"], act["method"]), (True, None, "POST"))
                self.assertIn(act["confirmation"], actions.CONFIRMATIONS)
                path = act["endpoint"].replace("/repos/acme/", "/repos/{slug}/").replace(
                    "/changes/acme/7/", "/changes/{slug}/{change_id}/").replace(ITEM, "{item_id}")
                self.assertIn(("POST", path), routes)
                body = {**act["pins"], **{i["name"]: "x" for i in act["inputs"]}, "confirmed": True}
                self.assertEqual(set(body) - set(allowed[act["endpoint"]]), set())
                self.assertIs(act["accepts_idempotency_key"], "idempotency_key" in allowed[act["endpoint"]])
        for land in (built[0], _all_actions(disabled_reason="Not yet.")[0]):  # enabled or not, it names its Change
            self.assertEqual(land["label"], "Land #7")
        self.assertEqual([a["accepts_idempotency_key"] for a in built],
                         [False, False, True, True, True, True, False, False, True, False, False, True, False])
        self.assertEqual(actions.IDEMPOTENT_ENDPOINTS, {"/trail/decisions", "/countersign", "/v2/trail/decisions"})
        for endpoint, accepts in (("/trail/decisions", True), ("/countersign", True), ("/v2/trail/decisions", True),
                                  ("/land-change", False), ("/publish-change", False), ("/trail/decisions/x", False),
                                  ("/v2/trail", False), ("/repos/acme/harness/audit", False), ("/countersign/", False)):
            with self.subTest(endpoint=endpoint):
                self.assertIs(actions.action("k", "K", "c", endpoint, pins={})["accepts_idempotency_key"], accepts)
        land = built[0]
        self.assertEqual(land["pins"], {"repo": "acme", "change_id": 7, "expected_head_sha": SHA, "method": "squash",
                                        "workstream": "ws-a"})
        self.assertEqual((land["confirmation"], land["inputs"]), ("hold_or_sha", []))
        self.assertIn("aaaaaaaaaaaa (squash)", land["consequence_label"])
        self.assertNotIn("base_branch", built[1]["pins"])
        self.assertEqual(built[2]["inputs"], [{"name": "why", "label": "Why", "type": "multiline", "required": True,
                                               "max_length": 4000}])
        self.assertEqual(built[4]["pins"], {"decision": "approve_design", "phase": "design", "workstream": "ws-a",
                                            "card_id": "t_d"})
        self.assertEqual(built[7]["pins"], {"revoke": True})
        self.assertEqual(built[8]["pins"], {"kind": "correction", "phase": "build", "supersedes_id": "d_9"})
        self.assertEqual(built[8]["endpoint"], "/v2/trail/decisions")
        self.assertEqual((built[9]["endpoint"], built[9]["pins"], built[9]["confirmation"], built[9]["label"]),
                         ("/changes/acme/7/refresh-gate", {"expected_head_sha": SHA, "workstream": "ws-a"}, "none",
                          "Refresh gate"))
        self.assertEqual((built[10]["endpoint"], built[10]["pins"], built[10]["confirmation"], built[10]["label"]),
                         ("/panels/evaluate", {"panel_id": "vp_0123abcdef", "workstream": "ws-a"}, "none",
                          "Re-evaluate panel"))
        self.assertEqual(api.PANEL_ID_RE, actions.PANEL_ID_RE)
        self.assertEqual((built[12]["pins"], built[12]["confirmation"], built[12]["label"], built[12]["inputs"]),
                         ({}, "none", "Check again", []))
        for bad in ("reply_blocked-" + "A" * 16, "x", "../reply_blocked-" + "a" * 16, None):
            with self.assertRaisesRegex(ValueError, "inbox item id"):
                actions.recheck_blocker_action(item_id=bad)  # type: ignore[arg-type]

    def test_disabled_actions_carry_a_reason_and_bad_facts_fail(self):
        for act in _all_actions(disabled_reason="Retry 2 of 4 is running"):
            with self.subTest(kind=act["kind"]):
                self.assertEqual((act["enabled"], act["disabled_reason"]), (False, "Retry 2 of 4 is running"))
                _schemas().ActionV2.model_validate(act)
        override = actions.add_evidence_action(supersedes_id="d_9", phase="merge", target_is_override=True)
        self.assertEqual((override["enabled"], override["disabled_reason"]), (False, actions.OVERRIDE_TARGET_REASON))
        self.assertTrue(actions.add_evidence_action(supersedes_id="d_9", phase="merge")["enabled"])
        with self.assertRaisesRegex(ValueError, "non-blank"):
            actions.revoke_harness_action(slug="acme", disabled_reason="  ")
        with self.assertRaisesRegex(ValueError, "confirmation"):
            actions.action("k", "K", "c", "/x", pins={}, confirmation="maybe")
        for name in ("repo", "confirmed"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "shadow"):
                actions.action("k", "K", "c", "/x", pins={"repo": "a"}, inputs=[actions.text_input(name, "N")])
        for slug in ("../etc", "a/b", "", ".hidden", "a..b", "x" * 200, None):
            with self.subTest(slug=slug), self.assertRaises(ValueError):
                actions.approve_harness_action(slug=slug, expected_digest="f" * 64)  # type: ignore[arg-type]
            with self.subTest(slug=slug), self.assertRaises(ValueError):
                actions.refresh_gate_action(slug=slug, change_id=7)  # type: ignore[arg-type]
        for pid in ("vp_ABCDEF", "vp_12345", "vp_" + "a" * 33, "xp_123456", " vp_123456", "vp_123456\n", "", None):
            with self.subTest(panel_id=pid), self.assertRaisesRegex(ValueError, "panel_id"):
                actions.recheck_panel_action(panel_id=pid)  # type: ignore[arg-type]

    def test_approve_design_and_add_evidence_actions_post_as_built(self):
        with isolated_hermes_home():
            _, client = _client()

            def post(act: dict[str, Any]) -> dict[str, Any]:
                res = client.post(f"{API}{act['endpoint']}", json={**act["pins"], "why": "Looks right",
                                                                     "confirmed": True})
                self.assertEqual(res.status_code, 201, res.text)
                return dict(res.json()["decision"])

            design = post(actions.approve_design_action(workstream="ws-a"))
            self.assertEqual(design["decision"], "approve_design")
            fix = post(actions.add_evidence_action(supersedes_id=design["id"], phase="design", workstream="ws-a"))
            from factonio import trail

            stored = trail.get_decision(fix["id"])
        self.assertEqual((stored["decision"], stored["phase"], stored["actor"]), ("correction", "design", "human"))
        self.assertEqual((fix["code"], fix["kind"], fix["supersedes_id"], fix["workstream"]),
                         ("correction", "correction", design["id"], "ws-a"))
        self.assertEqual(fix["evidence"], {"decision_kind": "correction"})

    def test_refresh_gate_and_panel_evaluate_accept_only_a_true_confirmed(self):
        """Both routes take the executor's ``confirmed: true`` (and bodies without it) past validation to the same
        ``404`` an empty store gives today; any other ``confirmed`` is a ``422`` before any lookup."""
        gate, panel = "/changes/acme/12/refresh-gate", "/panels/evaluate"
        with isolated_hermes_home() as home:
            _, client = _client()
            before = _snapshot(home)
            for path, body in ((gate, None), (gate, {}), (gate, {"confirmed": True}),
                               (gate, {"workstream": "ws-a", "expected_head_sha": SHA, "confirmed": True}),
                               (panel, {"workstream": "w1"}), (panel, {"workstream": "w1", "confirmed": True}),
                               (panel, {"panel_id": "vp_0123abcdef", "workstream": "ws-a", "confirmed": True})):
                with self.subTest(path=path, body=body):
                    res = client.post(f"{API}{path}", json=body) if body is not None else client.post(f"{API}{path}")
                    self.assertEqual(res.status_code, 404, res.text)
            for path, extra in ((gate, {}), (panel, {"workstream": "w1"})):
                for bad in (False, None, 1, "true", [True]):
                    with self.subTest(path=path, confirmed=bad):
                        res = client.post(f"{API}{path}", json={**extra, "confirmed": bad})
                        self.assertEqual(res.status_code, 422, res.text)
                        self.assertIn("confirmed, when sent, must be the JSON boolean true", res.text)
            self.assertEqual(_snapshot(home), before)

    def test_an_accepting_action_replays_one_row_for_a_repeated_idempotency_key(self):
        with isolated_hermes_home():
            _, client = _client()
            from factonio import trail

            def post_twice(act: dict[str, Any], key: str) -> list[Any]:
                self.assertTrue(act["accepts_idempotency_key"])
                body = {**act["pins"], "why": "Looks right", "confirmed": True, "idempotency_key": key}
                return [client.post(f"{API}{act['endpoint']}", json=body) for _ in range(2)]

            first, again = post_twice(actions.approve_design_action(workstream="ws-a"), "k-design")
            self.assertEqual((first.status_code, again.status_code, again.json()["replayed"]), (201, 200, True))
            self.assertEqual(again.json()["decision"]["id"], first.json()["decision"]["id"])
            fixes = post_twice(actions.add_evidence_action(supersedes_id=first.json()["decision"]["id"], phase="design",
                                                           workstream="ws-a"), "k-fix")
            self.assertEqual([(r.status_code, r.json()["replayed"]) for r in fixes], [(201, False), (200, True)])
            self.assertEqual(fixes[0].json()["decision"]["id"], fixes[1].json()["decision"]["id"])
            rows = trail.query_decisions(workstream="ws-a", limit=10)
        self.assertEqual(sorted(r["decision"] for r in rows), ["approve_design", "correction"])


class TestV2Schemas(unittest.TestCase):
    def test_strict_models_reject_inconsistent_payloads(self):
        from pydantic import ValidationError

        s = _schemas()
        good = actions.land_change_action(repo="a", change_id=1, expected_head_sha=SHA, method="merge")
        bad = [
            {**good, "enabled": False},
            {**good, "disabled_reason": "no"},
            {**good, "endpoint": "https://evil.example/x"},
            {**good, "endpoint": "/a/../b"},
            {**good, "method": "GET"},
            {**good, "confirmation": "later"},
            {**good, "extra": 1},
            {**good, "pins": {"confirmed": True}},
            {**good, "inputs": [actions.text_input("repo", "Repo")]},
            {**good, "inputs": [actions.text_input("why", "W"), actions.text_input("why", "W")]},
            {**good, "inputs": [{**actions.text_input("why", "W"), "max_length": 0}]},
            {**good, "inputs": [{**actions.text_input("why", "W"), "required": 1}]},
            {**good, "label": " "},
            {k: v for k, v in good.items() if k != "accepts_idempotency_key"},
            {**good, "accepts_idempotency_key": 0},
            {**good, "accepts_idempotency_key": "false"},
        ]
        for payload in bad:
            with self.subTest(payload=payload), self.assertRaises(ValidationError):
                s.ActionV2.model_validate(payload)
        events = [{"seq": 2, "entity": "trail", "id": "*", "version": "v"}, {"seq": 2, "entity": "x", "id": "*",
                                                                             "version": "v"}]
        for payload in ({"cursor": "c", "reset": False, "events": events},
                        {"cursor": "c", "reset": True, "events": events[:1]},
                        {"cursor": "c", "reset": False, "events": [{**events[0], "seq": True}]}):
            with self.subTest(payload=payload), self.assertRaises(ValidationError):
                s.EventsResponse.model_validate(payload)
        tax = taxonomy.taxonomy_payload()
        s.TaxonomyResponse.model_validate(tax)
        clash = {**tax, "decision_types": [*tax["decision_types"], {**tax["decision_types"][1], "aliases": ["note"]}]}
        with self.assertRaises(ValidationError):
            s.TaxonomyResponse.model_validate(clash)
        with self.assertRaises(ValidationError):
            s.V2Error.model_validate({"detail": {"code": "teapot", "message": "x"}})
        for name in ("ActionV2", "ActionInputV2", "V2Error", "TaxonomyResponse", "TaxonomyPhase", "EventsResponse",
                     "ChangeEvent", "V2RefreshResponse", "UnitNeedRefV2", "FramingActiveV2"):
            self.assertIn(name, s.__all__)
        generated = (PLUGIN_ROOT / "src/desktop/types/api.generated.ts").read_text(encoding="utf-8")
        for name in ("ActionV2", "ActionInputV2", "V2Error", "TaxonomyResponse", "TaxonomyPhase", "EventsResponse",
                     "V2RefreshResponse", "UnitNeedRefV2", "FramingActiveV2"):
            self.assertIn(f"export interface {name} {{", generated)

    def test_rail_fields_are_validated_fail_closed(self):
        from pydantic import ValidationError

        s = _schemas()
        unit = {"key": "pr:1", "title": "U", "state": "queued", "spine": ["pending"] * 4, "badge": "Queued", "tone": None,
                "change": None, "featured_stage": "build", "merge_state": "not_started", "activity": "queued",
                "status_line": "Queued", "active_seconds": 0, "live_anchors_ms": [],
                "need": {"item_id": "land_change-0", "kind": "land_change"}}
        s.UnitSummaryV2.model_validate(unit)
        for bad in ({"merge_state": "ready_to_land"}, {"activity": "idle"}, {"badge": "Passed"}, {"status_line": ""}, {"status_line": " "}, {"status_line": "x" * 81}, {"status_line": "a\x00b"},
                    {"active_seconds": -1}, {"active_seconds": 1.5}, {"live_anchors_ms": [2, 1]},
                    {"active_seconds": None, "live_anchors_ms": [1]},
                    {"need": {"item_id": " ", "kind": "land_change"}}, {"need": {"item_id": "x", "kind": "nope"}}):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                s.UnitSummaryV2.model_validate({**unit, **bad})
        active = {"phase": "define", "label": "Define", "vendor": None, "model_short": None, "active_seconds": 0,
                  "anchor_epoch_ms": None}
        s.FramingActiveV2.model_validate(active)
        s.FramingActiveV2.model_validate({**active, "active_seconds": None})  # no recorded attempt: no clock
        s.UnitSummaryV2.model_validate({**unit, "active_seconds": None})
        for bad in ({"active_seconds": -1}, {"phase": "build"}, {"active_seconds": 1.5}, {"active_seconds": "0"}):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                s.FramingActiveV2.model_validate({**active, **bad})
        summary = {"need_you_count": 0, "running_count": 0, "audit_count": 0, "preview": [],
                   "outside_need_you_count": None, "maintenance_count": 0}
        item = {"id": "land_change-0", "kind": "land_change", "needs_you": False, "title": "T", "sentence": "S",
                "context": None, "workstream": None, "unit_key": None, "repo": None, "card_id": None,
                "created_ms": None, "deep_link": "/v2/inbox", "actions": [], "in_session": None}
        inbox = {"scope": "global", "summary": summary, "items": [item, item], "version": "i0"}
        session = {**inbox, "scope": "session", "summary": {**summary, "outside_need_you_count": 2}}
        for good in (inbox, session, {**inbox, "items": [{**item, "in_session": True}, {**item, "in_session": False}]}):
            s.InboxResponse.model_validate(good)
        for bad in ({**inbox, "summary": {**summary, "outside_need_you_count": 0}},
                    {**session, "summary": summary}, {**session, "summary": {**summary, "outside_need_you_count": -1}},
                    {**inbox, "items": [item, {**item, "in_session": True}]},
                    {**session, "items": [{**item, "in_session": True}, {**item, "in_session": True}]}):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                s.InboxResponse.model_validate(bad)
        status = {"ok": True, "repos_count": 0, "counts": {}, "models": {}, "cross_model_warning": None,
                  "api_version": 1, "capabilities": [], "attention": summary}
        s.StatusResponse.model_validate(status)
        with self.assertRaises(ValidationError):
            s.StatusResponse.model_validate({**status, "attention": {**summary, "outside_need_you_count": 0}})


# --- watermark, cursor codec, memo ----------------------------------------------------------------------------


_FP = (("a", "0"), ("c", "1" * 16), ("g", "0"), ("r", "abcdef0123456789"))


def _mark(k: int = 3, t: int = 4, **lineage: str) -> watermark.Watermark:
    lin = {"ka": "2" * 16, "ki": "3" * 16, "ta": "0", "ti": "4" * 16, **lineage}
    return watermark.Watermark(k, t, _FP, tuple(sorted(lin.items())))


def _raw_cursor(body: Any) -> str:
    raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


class TestCursorCodec(unittest.TestCase):
    def test_round_trip_is_canonical(self):
        mark = _mark()
        text = watermark.encode_cursor(mark)
        self.assertRegex(text, r"\A[A-Za-z0-9_-]+\Z")
        self.assertEqual(watermark.decode_cursor(text), mark)
        decoded = json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)))
        self.assertEqual(decoded, {"v": 1, "k": 3, "t": 4, "f": dict(mark.f), "l": dict(mark.lin)})

    def test_strict_decode_rejects_every_malformed_or_tampered_cursor(self):
        good = watermark.encode_cursor(_mark())
        f, lin = dict(_mark().f), dict(_mark().lin)
        body = {"v": 1, "k": 3, "t": 4, "f": f, "l": lin}
        cases = [
            None, 7, "", "x" * 513, good + "=", good.replace("_", "/") + "+", "not base64!", good[:-2],
            good[:-1] + ("A" if good[-1] != "A" else "B"),
            base64.urlsafe_b64encode(b"\xff\xfe").decode().rstrip("="),
            _raw_cursor([1, 2]), _raw_cursor({**body, "v": 2}), _raw_cursor({**body, "v": True}),
            _raw_cursor({k: v for k, v in body.items() if k != "t"}), _raw_cursor({**body, "x": 1}),
            _raw_cursor({**body, "k": -1}), _raw_cursor({**body, "k": True}), _raw_cursor({**body, "t": 1.0}),
            _raw_cursor({**body, "k": 2**63}), _raw_cursor({**body, "f": {**f, "z": "0"}}),
            _raw_cursor({**body, "f": {k: v for k, v in f.items() if k != "a"}}),
            _raw_cursor({**body, "f": {**f, "c": "XYZ"}}), _raw_cursor({**body, "f": {**f, "c": 0}}),
            _raw_cursor({**body, "f": []}), _raw_cursor({k: v for k, v in body.items() if k != "l"}),
            _raw_cursor({**body, "l": f}), _raw_cursor({**body, "l": {**lin, "ka": "A" * 16}}),
            _raw_cursor({**body, "l": {**lin, "ti": None}}), _raw_cursor({**body, "l": {**lin, "kx": "0"}}),
            base64.urlsafe_b64encode(json.dumps(body, sort_keys=True).encode()).decode().rstrip("="),
            base64.urlsafe_b64encode(b'{"f":{},"k":1,"k":1,"l":{},"t":1,"v":1}').decode().rstrip("="),
            base64.urlsafe_b64encode(b"[" * 5000 + b"]" * 5000).decode().rstrip("=")[:512],
        ]
        for text in cases:
            with self.subTest(text=text if not isinstance(text, str) else text[:40]), self.assertRaises(ValueError):
                watermark.decode_cursor(text)
        self.assertEqual(watermark.decode_cursor(_raw_cursor({**body, "k": 2**63 - 1})).k, 2**63 - 1)


class TestMemo(unittest.TestCase):
    def setUp(self):
        memo.clear()
        self.addCleanup(memo.clear)

    def test_hits_recompute_on_new_version_and_evicts_lru(self):
        calls: list[str] = []

        def compute(tag: str) -> Any:
            return lambda: calls.append(tag) or tag

        self.assertEqual(memo.get_or_compute("ws", "v1", compute("a")), "a")
        self.assertEqual(memo.get_or_compute("ws", "v1", compute("b")), "a")
        self.assertEqual(memo.get_or_compute("ws", "v2", compute("c")), "c")
        self.assertEqual(calls, ["a", "c"])
        with mock.patch.object(memo, "MAX_ENTRIES", 2):
            memo.get_or_compute("x", 1, lambda: "x")
            memo.get_or_compute("ws", "v2", compute("unused"))  # touch: x is now least recent
            memo.get_or_compute("y", 1, lambda: "y")
            self.assertEqual(memo.size(), 2)
            self.assertEqual(memo.get_or_compute("x", 1, lambda: "x2"), "x2")
            self.assertEqual(memo.get_or_compute("y", 1, lambda: "y2"), "y")
        self.assertEqual(memo.MAX_ENTRIES, 512)

    def test_exceptions_store_nothing_and_threads_share_one_bounded_cache(self):
        with self.assertRaises(KeyError):
            memo.get_or_compute("k", 1, lambda: {}["missing"])
        self.assertEqual(memo.size(), 0)

        def worker(n: int) -> None:
            for i in range(200):
                memo.get_or_compute(f"k{(n * 200 + i) % 700}", 1, lambda value=i: value)

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        self.assertEqual(memo.size(), memo.MAX_ENTRIES)

    def _leader(self, version: Any, outcome: Any, calls: list[Any]) -> tuple[threading.Thread, threading.Event]:
        """A thread computing ``("k", version)`` and blocked inside ``fn`` until the returned ``release`` is set."""
        started, release = threading.Event(), threading.Event()

        def fn() -> Any:
            calls.append(version)
            started.set()
            self.assertTrue(release.wait(10))
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        leader = threading.Thread(target=self._call, args=(version, fn), daemon=True)
        leader.start()
        self.assertTrue(started.wait(10))
        return leader, release

    def _call(self, version: Any, fn: Any) -> None:
        try:
            self.results.append(memo.get_or_compute("k", version, fn))
        except BaseException as exc:  # recorded for the assertion: every caller's exception is the point
            self.results.append(exc)

    def _waiters(self, count: int, version: Any) -> list[threading.Thread]:
        """``count`` callers of ``("k", version)``, returned once every one is blocked on another thread's flight."""
        waiting, real = threading.Semaphore(0), memo.Batch._await_others

        def await_others(batch: Any) -> None:
            waiting.release()
            real(batch)

        threads = [threading.Thread(target=self._call, args=(version, lambda: self.fail("a waiter computed")),
                                    daemon=True) for _ in range(count)]
        with mock.patch.object(memo.Batch, "_await_others", await_others):
            for th in threads:
                th.start()
            for _ in threads:
                self.assertTrue(waiting.acquire(timeout=10))
        return threads

    def test_concurrent_callers_of_one_key_and_version_share_one_run(self):
        self.results, calls = [], []
        leader, release = self._leader("v1", {"value": 1}, calls)
        threads = [leader, *self._waiters(7, "v1")]
        release.set()
        for th in threads:
            th.join(10)
        self.assertEqual(calls, ["v1"])
        self.assertEqual(len(self.results), 8)
        self.assertTrue(all(r == {"value": 1} for r in self.results))
        self.assertEqual(memo.get_or_compute("k", "v1", lambda: self.fail("recomputed a stored value")), {"value": 1})
        self.assertEqual(memo._FLIGHTS, {})

    def test_an_exception_reaches_every_waiter_is_never_stored_and_the_next_call_recomputes(self):
        self.results, calls = [], []
        boom = KeyError("boom")
        leader, release = self._leader("v1", boom, calls)
        threads = [leader, *self._waiters(4, "v1")]
        release.set()
        for th in threads:
            th.join(10)
        self.assertEqual(len(self.results), 5)
        self.assertTrue(all(r is boom for r in self.results))
        self.assertEqual((memo.size(), memo._FLIGHTS), (0, {}))
        self.assertEqual(memo.get_or_compute("k", "v1", lambda: "fresh"), "fresh")
        self.assertEqual(calls, ["v1"])

    def test_a_distinct_version_never_waits_and_a_reentrant_call_does_not_deadlock(self):
        self.results, calls = [], []
        leader, release = self._leader("v1", "old", calls)
        self.assertEqual(memo.get_or_compute("k", "v2", lambda: "new"), "new")  # v1 is still in flight
        release.set()
        leader.join(10)
        self.assertEqual((calls, self.results), (["v1"], ["old"]))
        inner: list[Any] = []

        def outer() -> str:
            inner.append(memo.get_or_compute("r", 1, lambda: "inner"))
            return "outer"

        th = threading.Thread(target=lambda: inner.append(memo.get_or_compute("r", 1, outer)), daemon=True)
        th.start()
        th.join(10)
        self.assertFalse(th.is_alive())
        self.assertEqual(inner, ["inner", "outer"])
        self.assertEqual(memo.get_or_compute("r", 1, lambda: "x"), "outer")

    def test_a_batch_computes_only_its_claims_waits_for_others_and_skips_left_out_names(self):
        self.results, calls = [], []
        leader, release = self._leader("v1", "a", calls)  # thread A owns ("k", "v1")
        memo.get_or_compute("hit", 1, lambda: "h")
        claimed: list[Any] = []
        out: dict[str, Any] = {}

        def batch() -> None:
            with memo.Batch[str]() as b:
                b.claim({"x": ("k", "v1"), "y": ("y", 1), "z": ("z", 1), "h": ("hit", 1)},
                        lambda own: claimed.append(own) or {"y": "computed"})
            out.update(b.values)

        th = threading.Thread(target=batch, daemon=True)
        waiting, real = threading.Event(), memo.Batch._await_others
        with mock.patch.object(memo.Batch, "_await_others", lambda b: waiting.set() or real(b)):
            th.start()
            self.assertTrue(waiting.wait(10))
        self.assertEqual(memo.get_or_compute("y", 1, lambda: "recomputed"), "computed")  # stored before waiting
        release.set()
        th.join(10)
        leader.join(10)
        self.assertEqual((claimed, out), ([["y", "z"]], {"x": "a", "y": "computed", "h": "h"}))
        self.assertEqual((memo.get_or_compute("z", 1, lambda: "later"), memo._FLIGHTS), ("later", {}))

    def test_computations_leave_the_callers_collector_state_alone(self):
        self.addCleanup(gc.enable if gc.isenabled() else gc.disable)
        seen: list[bool] = []
        for initially in (True, False):
            gc.enable() if initially else gc.disable()
            seen.clear()
            self.assertEqual(memo.get_or_compute(("g", initially), 1, lambda: seen.append(gc.isenabled()) or "v"), "v")
            with self.assertRaises(KeyError):
                memo.get_or_compute(("g", initially), 2, lambda: seen.append(gc.isenabled()) or {}["missing"])
            self.assertEqual((seen, gc.isenabled()), ([initially] * 2, initially))
        self.results, calls = [], []
        gc.enable()
        leader, release = self._leader("v1", "a", calls)  # a caller's own toggle mid-computation is kept
        gc.disable()
        release.set()
        leader.join(10)
        self.assertEqual((self.results, gc.isenabled()), (["a"], False))


class TestWatermark(unittest.TestCase):
    def test_empty_home_reads_zero_without_creating_anything(self):
        with isolated_hermes_home() as home:
            before = sorted(p.name for p in home.rglob("*"))
            mark = watermark.read_watermark()
            self.assertEqual((mark.k, mark.t, mark.fingerprints()), (0, 0, dict.fromkeys(watermark.FINGERPRINT_KEYS,
                                                                                          "0")))
            self.assertEqual(sorted(p.name for p in home.rglob("*")), before)

    def test_each_source_moves_only_its_component(self):
        with isolated_hermes_home() as home:
            _, client = _client()
            _card(home, "t_1", "ws-a")
            m1 = watermark.read_watermark()
            self.assertGreater(m1.k, 0)
            _event(home, "t_1", "heartbeat")
            self.assertEqual(watermark.read_watermark(), m1)
            _decide(client, "ws-other")  # a Workstream with history: never one whose Cards have none (ws-a)
            m2 = watermark.read_watermark()
            self.assertEqual((m2.k, m2.t, m2.f), (m1.k, 1, m1.f))
            data = home / "plugin-data" / "factonio"
            for key, path in (("g", data / "pr-gates" / "acme__1.json"), ("r", data / "repos.json"),
                              ("a", data / "harness_approvals.json"), ("c", home / "config.yaml")):
                with self.subTest(source=key):
                    before = watermark.read_watermark()
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(f"{key}-{time.time_ns()}", encoding="utf-8")
                    after = watermark.read_watermark()
                    changed = {k for k in watermark.FINGERPRINT_KEYS
                               if before.fingerprints()[k] != after.fingerprints()[k]}
                    self.assertEqual(changed, {key})
                    self.assertNotEqual(before.token(), after.token())

    def test_workstream_versions(self):
        with isolated_hermes_home() as home:
            _, client = _client()
            _decide(client, "ws-b")  # its history first: a note never stands in for a lost one
            _card(home, "t_1", "ws-a")
            _card(home, "t_2", "ws-b")
            _event(home, "t_1", "heartbeat")
            with watermark.open_kanban() as kconn, watermark.open_trail() as tconn:
                both = {"until_k": 99, "until_t": 99}
                self.assertEqual(watermark.workstream_versions(kconn, ["ws-a", "ws-b", "ws-z", "ws-a"], **both),
                                 {"ws-a": "k1", "ws-b": "k2", "ws-z": "k0"})
                self.assertEqual(watermark.workstream_versions(kconn, ["ws-a", "ws-b"], trail_conn=tconn, **both),
                                 {"ws-a": "k1.t0", "ws-b": "k2.t1"})
                self.assertEqual(watermark.workstream_versions(kconn, [], **both), {})
                # Ids past the returned cursor (a concurrent commit) never surface in a version.
                self.assertEqual(watermark.workstream_versions(kconn, ["ws-a", "ws-b"], trail_conn=tconn, until_k=1,
                                                               until_t=0), {"ws-a": "k1.t0", "ws-b": "k0.t0"})
                self.assertEqual(watermark.workstream_versions(kconn, ["ws-b"], trail_conn=tconn, until_k=2,
                                                               until_t=1), {"ws-b": "k2.t1"})
            self.assertEqual(watermark.workstream_versions(None, ["ws-a"], until_k=9, until_t=9), {"ws-a": "k0"})

    def test_dir_fingerprint_skips_an_entry_renamed_away_mid_scan(self):
        with isolated_hermes_home() as home:
            gates = home / "pr-gates"
            self.assertEqual(watermark._dir_fingerprint(gates), watermark.ABSENT)
            gates.mkdir()
            (gates / "acme__1.json").write_text("{}", encoding="utf-8")
            (gates / "acme__2.json.tmp").write_text("{}", encoding="utf-8")
            self.assertEqual(watermark._dir_fingerprint(gates / "acme__1.json"), watermark.ABSENT)
            real_scandir = watermark.os.scandir

            class Vanishing:
                """`os.scandir` whose ``.tmp`` entries were renamed away between listing and ``stat``."""

                def __init__(self, path: Any) -> None:
                    self._it = real_scandir(path)

                def __enter__(self) -> Any:
                    return self

                def __exit__(self, *exc: Any) -> None:
                    self._it.close()

                def __iter__(self) -> Iterator[Any]:
                    for entry in self._it:
                        if entry.name.endswith(".tmp"):
                            entry = SimpleNamespace(name=entry.name,
                                                    stat=mock.Mock(side_effect=FileNotFoundError(2, "gone")))
                        yield entry

            with mock.patch.object(watermark.os, "scandir", Vanishing):
                racing = watermark._dir_fingerprint(gates)
            (gates / "acme__2.json.tmp").unlink()
            settled = watermark._dir_fingerprint(gates)
        self.assertNotEqual(racing, watermark.ABSENT)
        self.assertEqual(racing, settled)

    def test_same_lineage_rules(self):
        a, b = "a" * 16, "b" * 16
        none = {"ka": "0", "ki": "0", "ta": "0", "ti": "0"}

        def same(old: watermark.Watermark, new: watermark.Watermark) -> bool:
            return watermark.same_lineage(old, new, None, None)

        self.assertTrue(same(_mark(0, 0, **none), _mark(0, 0, **none)))
        # A store created after the cursor has no older lineage: the delta from 0 covers it.
        self.assertTrue(same(_mark(0, 0, **none), _mark(0, 0, **{**none, "ki": a, "ti": b})))
        self.assertTrue(same(_mark(1, 1, **{**none, "ki": a, "ti": b}), _mark(1, 1, **{**none, "ki": a, "ti": b})))
        for old, new in (({"ki": a}, {"ki": b}), ({"ti": a}, {"ti": b}), ({"ki": a}, {}), ({"ti": a}, {})):
            with self.subTest(old=old, new=new):
                self.assertFalse(same(_mark(0, 0, **{**none, **old}), _mark(0, 0, **{**none, **new})))
        for (ok, ot), (nk, nt) in (((2, 0), (1, 0)), ((0, 2), (0, 1))):
            with self.subTest(old=(ok, ot), new=(nk, nt)):
                self.assertFalse(same(_mark(ok, ot, **none), _mark(nk, nt, **none)))
        # The anchored row must still be there (no connection: the row reads as missing).
        self.assertFalse(same(_mark(1, 0, **{**none, "ka": a}), _mark(1, 0, **none)))
        self.assertFalse(same(_mark(0, 1, **{**none, "ta": a}), _mark(0, 1, **none)))

    def test_unreadable_stores_fail_closed_without_naming_paths(self):
        with isolated_hermes_home() as home:
            (home / "kanban.db").write_bytes(b"not a database" * 100)
            with self.assertRaises(watermark.StoreUnavailableError) as ctx:
                watermark.read_watermark()
            self.assertNotIn(str(home), str(ctx.exception))
        with isolated_hermes_home(fresh=True) as home:
            (home / "plugin-data" / "factonio" / "trail.db").mkdir(parents=True)
            with self.assertRaises(watermark.StoreUnavailableError):
                watermark.read_watermark()


# --- routes ---------------------------------------------------------------------------------------------------


class TestV2Routes(unittest.TestCase):
    def _get(self, client: Any, path: str, **kw: Any) -> Any:
        return client.get(f"{API}{path}", **kw)

    def test_taxonomy_route_serves_the_validated_payload(self):
        with isolated_hermes_home():
            _, client = _client()
            res = self._get(client, "/v2/meta/taxonomy", params={"profile": "factonio"})
            self.assertEqual(res.status_code, 200, res.text)
            self.assertEqual(res.json(), taxonomy.taxonomy_payload())
            bad = self._get(client, "/v2/meta/taxonomy", params={"x": "1"})
        self.assertEqual((bad.status_code, bad.json()["detail"]["code"]), (422, "invalid_request"))

    def test_cursor_etag_304_and_change_events(self):
        with isolated_hermes_home() as home:
            _, client = _client()
            first = self._get(client, "/v2/events")
            self.assertEqual(first.status_code, 200)
            body = first.json()
            self.assertEqual((body["reset"], body["events"]), (False, []))
            cursor = body["cursor"]
            self.assertEqual(first.headers["etag"], f'"{cursor}"')
            for tag in (f'"{cursor}"', f'W/"{cursor}"', f'"other", "{cursor}"'):
                with self.subTest(tag=tag):
                    res = self._get(client, "/v2/events", params={"since": cursor}, headers={"If-None-Match": tag})
                    self.assertEqual((res.status_code, res.content, res.headers["etag"]), (304, b"", f'"{cursor}"'))
            self.assertEqual(self._get(client, "/v2/events", headers={"If-None-Match": f'"{cursor}"'}).status_code,
                             304)
            # RFC 9110: a comma inside a quoted entity tag never splits it; `*` matches any current cursor.
            for tag, status in ((f'"x,{cursor},y"', 200), (f'W/"x, {cursor}"', 200), (f'"x",W/"{cursor}"', 304),
                                ("*", 304), (" * ", 304), ('"*"', 200)):
                for params in ({}, {"since": cursor}):
                    with self.subTest(tag=tag, params=params):
                        res = self._get(client, "/v2/events", params=params, headers={"If-None-Match": tag})
                        self.assertEqual(res.status_code, status, res.text)
            stale = self._get(client, "/v2/events", params={"since": cursor}, headers={"If-None-Match": '"nope"'})
            self.assertEqual((stale.status_code, stale.json()["events"]), (200, []))

            _decide(client, "ws-a")
            res = self._get(client, "/v2/events", params={"since": cursor}, headers={"If-None-Match": f'"{cursor}"'})
            self.assertEqual(res.status_code, 200)
            events = res.json()["events"]
            self.assertEqual([(e["entity"], e["id"]) for e in events], [
                ("workstream", "ws-a"), ("trail", "*"), ("inbox", "*"), ("insights", "*"), ("status", "*")])
            self.assertEqual([e["seq"] for e in events], [1, 2, 3, 4, 5])
            self.assertEqual(events[0]["version"], "k0.t1")
            cursor = res.json()["cursor"]

            _card(home, "t_1", "ws-b")
            res = self._get(client, "/v2/events", params={"since": cursor})
            self.assertEqual([(e["entity"], e["id"]) for e in res.json()["events"]], [
                ("workstream", "ws-b"), ("inbox", "*"), ("insights", "*"), ("status", "*")])
            cursor = res.json()["cursor"]
            _event(home, "t_1", "heartbeat")
            res = self._get(client, "/v2/events", params={"since": cursor})
            self.assertEqual((res.json()["events"], res.json()["cursor"]), ([], cursor))

            gates = home / "plugin-data" / "factonio" / "pr-gates"
            gates.mkdir(parents=True, exist_ok=True)
            (gates / "acme__1.json").write_text("{}", encoding="utf-8")
            res = self._get(client, "/v2/events", params={"since": cursor})
            self.assertEqual([(e["entity"], e["id"]) for e in res.json()["events"]], [
                ("workstream", "*"), ("inbox", "*"), ("status", "*")])

    def test_an_effective_policy_change_invalidates_every_workstream(self):
        policy = [("workstream", "*"), ("repos", "*"), ("policy", "*"), ("inbox", "*"), ("insights", "*"),
                  ("status", "*")]
        with isolated_hermes_home() as home:
            api, client = _client()
            cfg = api._config

            def set_global(value: str) -> None:
                (home / "config.yaml").write_text(
                    f"plugins:\n  entries:\n    factonio:\n      settings:\n        default_merge_policy: {value}\n",
                    encoding="utf-8")

            def set_repo(value: str) -> None:
                cfg.save_repos_store({"acme-sample": {"slug": "acme-sample", "full_name": "acme/sample",
                                                      "merge_policy": value}})

            set_global("ask")
            set_repo("ask")
            cursor = self._get(client, "/v2/events").json()["cursor"]
            for source, change, effective in (
                    ("config.yaml", lambda: set_global("auto"), cfg.resolve_default_merge_policy),
                    ("repos.json", lambda: set_repo("auto"), lambda: cfg.resolve_merge_policy(repo_slug="acme-sample"))):
                with self.subTest(source=source):
                    self.assertEqual(effective(), "ask")
                    change()
                    self.assertEqual(effective(), "auto")
                    body = self._get(client, "/v2/events", params={"since": cursor}).json()
                    self.assertEqual(([(e["entity"], e["id"]) for e in body["events"]], body["reset"]),
                                     (policy, False))
                    cursor = body["cursor"]

    def test_a_correction_also_changes_the_superseded_rows_workstream(self):
        with isolated_hermes_home():
            _, client = _client()
            original = _decision_id(client, "ws-a")
            cursor = self._get(client, "/v2/events").json()["cursor"]
            _decision_id(client, None, decision="correction", supersedes_id=original)
            res = self._get(client, "/v2/events", params={"since": cursor})
            self.assertEqual([(e["id"], e["version"]) for e in res.json()["events"] if e["entity"] == "workstream"],
                             [("ws-a", "k0.t2")])
            cursor = res.json()["cursor"]
            _decision_id(client, "ws-b", decision="correction", supersedes_id=original)
            res = self._get(client, "/v2/events", params={"since": cursor})
        self.assertEqual([(e["id"], e["version"]) for e in res.json()["events"] if e["entity"] == "workstream"],
                         [("ws-a", "k0.t3"), ("ws-b", "k0.t3")])

    def test_versions_never_run_past_the_returned_cursor(self):
        with isolated_hermes_home():
            _, client = _client()
            since = watermark.read_watermark()
            _decide(client, "ws-a")
            mark = watermark.read_watermark()
            _decide(client, "ws-a")  # committed after the watermark was captured
            events, cursor, _ = feed.changes_since(since, mark)
        self.assertEqual(watermark.decode_cursor(cursor), mark)
        self.assertEqual([(e["id"], e["version"]) for e in events if e["entity"] == "workstream"], [("ws-a", "k0.t1")])

    def test_barrier_tainted_and_path_like_workstreams_never_leave(self):
        with isolated_hermes_home() as home:
            _, client = _client()
            cursor = self._get(client, "/v2/events").json()["cursor"]
            for i, ws in enumerate(("Hold-Out-x", "a/b", "../up", str(home), "", None)):
                _card(home, f"t_{i}", ws)
            res = self._get(client, "/v2/events", params={"since": cursor})
        self.assertEqual([(e["entity"], e["id"]) for e in res.json()["events"]],
                         [("inbox", "*"), ("insights", "*"), ("status", "*")])
        self.assertNotIn(str(home), res.text)
        self.assertNotIn("/home/", res.text)

    def test_long_poll_returns_on_change_or_after_wait(self):
        with isolated_hermes_home():
            _, client = _client()
            cursor = self._get(client, "/v2/events").json()["cursor"]
            start = time.monotonic()
            res = self._get(client, "/v2/events", params={"since": cursor, "wait": "1"})
            self.assertGreaterEqual(time.monotonic() - start, 0.9)
            self.assertEqual((res.status_code, res.json()["events"]), (200, []))
            res = self._get(client, "/v2/events", params={"since": cursor, "wait": "1"},
                            headers={"If-None-Match": f'"{cursor}"'})
            self.assertEqual(res.status_code, 304)
            timer = threading.Timer(0.6, _decide, args=(client,))
            start = time.monotonic()
            timer.start()
            try:
                res = self._get(client, "/v2/events", params={"since": cursor, "wait": "10"})
            finally:
                timer.join()
            elapsed = time.monotonic() - start
        self.assertLess(elapsed, 2.5)
        self.assertIn(("trail", "*"), [(e["entity"], e["id"]) for e in res.json()["events"]])

    def test_invalid_requests_use_the_v2_envelope(self):
        with isolated_hermes_home():
            api, client = _client()
            cursor = self._get(client, "/v2/events").json()["cursor"]
            cases: list[Any] = [{"wait": w} for w in ("26", "-1", "1.5", "01", "abc", "", " 1", "1e1")]
            cases += [{"since": s} for s in ("", "garbage!", cursor[:-1] + ("A" if cursor[-1] != "A" else "B"))]
            cases += [{"limit": "5"}, [("since", cursor), ("since", cursor)], [("wait", "1"), ("wait", "1")]]
            for params in cases:
                with self.subTest(params=params):
                    res = self._get(client, "/v2/events", params=params)
                    self.assertEqual(res.status_code, 422, res.text)
                    self.assertEqual(set(res.json()), {"detail"})
                    self.assertEqual(res.json()["detail"]["code"], "invalid_request")
                    api._schemas.V2Error.model_validate(res.json())
            self.assertEqual(self._get(client, "/v2/events", params={"wait": "0"}).status_code, 200)

    def test_cursor_from_an_older_store_lineage_resets(self):
        with isolated_hermes_home():
            _, client = _client()
            _decide(client)
            _decide(client)
            old = self._get(client, "/v2/events").json()["cursor"]
        with isolated_hermes_home():
            _, client = _client()
            _decide(client)
            res = self._get(client, "/v2/events", params={"since": old})
            current = self._get(client, "/v2/events").json()["cursor"]
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"cursor": current, "reset": True, "events": []})

    def _rows(self, store: str, home: Path, client: Any, tag: str, n: int) -> None:
        for i in range(n):
            if store == "kanban":
                _card(home, f"t_{tag}_{i}", f"ws-{tag}-{i}")
            else:
                _decide(client, f"ws-{tag}-{i}")

    def test_same_path_store_recreation_resets_whatever_the_new_maxima(self):
        for store in ("kanban", "trail"):
            for new_rows, reused_inode in itertools.product((1, 2, 3), (False, True)):  # vs the replaced store's 2
                inode = mock.patch.object(watermark, "_file_identity", return_value="f" * 16) if reused_inode \
                    else contextlib.nullcontext()
                with self.subTest(store=store, new_rows=new_rows, reused_inode=reused_inode), inode, \
                        isolated_hermes_home() as home:
                    _, client = _client()
                    self._rows(store, home, client, "old", 2)
                    old = self._get(client, "/v2/events").json()["cursor"]
                    path = home / "kanban.db" if store == "kanban" else home / "plugin-data/factonio/trail.db"
                    for suffix in ("", "-wal", "-shm"):
                        Path(f"{path}{suffix}").unlink(missing_ok=True)
                    if store == "trail":
                        init_trail_store()  # Trail writers never recreate a lost store
                    self._rows(store, home, client, "new", new_rows)
                    current = self._get(client, "/v2/events").json()["cursor"]
                    self.assertNotEqual(current, old)
                    for headers in ({}, {"If-None-Match": f'"{old}"'}, {"If-None-Match": "*"}):
                        res = self._get(client, "/v2/events", params={"since": old}, headers=headers)
                        self.assertEqual((res.status_code, res.headers["etag"]), (200, f'"{current}"'), headers)
                        self.assertEqual(res.json(), {"cursor": current, "reset": True, "events": []})
                    # The replacement store's later writes flow normally from the reset cursor.
                    self._rows(store, home, client, "next", 1)
                    res = self._get(client, "/v2/events", params={"since": current})
                    body = res.json()
                    self.assertEqual((res.status_code, body["reset"]), (200, False))
                    self.assertEqual([e["id"] for e in body["events"] if e["entity"] == "workstream"], ["ws-next-0"])

    def test_first_and_later_inserts_into_the_same_stores_never_reset(self):
        with isolated_hermes_home() as home:
            _, client = _client()
            with _kanban(home):
                pass  # existing, empty kanban.db and trail.db (k == 0)
            cursor = self._get(client, "/v2/events").json()["cursor"]
            for i in (1, 2, 3):
                _decide(client, f"ws-{i}")  # its history first: a note never stands in for a lost one
                _card(home, f"t_{i}", f"ws-{i}")
                res = self._get(client, "/v2/events", params={"since": cursor},
                                headers={"If-None-Match": f'"{cursor}"'})
                body = res.json()
                self.assertEqual((res.status_code, body["reset"]), (200, False))
                self.assertEqual([e["id"] for e in body["events"] if e["entity"] == "workstream"], [f"ws-{i}"])
                cursor = body["cursor"]
                still = self._get(client, "/v2/events", params={"since": cursor},
                                  headers={"If-None-Match": f'"{cursor}"'})
                self.assertEqual(still.status_code, 304)
            # `hermes kanban gc` pruning old events (here the earliest) keeps the lineage: only the cursor's row anchors.
            with _kanban(home) as conn:
                conn.execute("DELETE FROM task_events WHERE id = 1")
            _card(home, "t_4", "ws-4")
            body = self._get(client, "/v2/events", params={"since": cursor}).json()
            self.assertEqual((body["reset"], [e["id"] for e in body["events"] if e["entity"] == "workstream"]),
                             (False, ["ws-4"]))

    def test_unreadable_store_is_503_store_unavailable(self):
        with isolated_hermes_home() as home:
            _, client = _client()
            cursor = self._get(client, "/v2/events").json()["cursor"]
            (home / "kanban.db").write_bytes(b"\x00garbage" * 512)
            for params, headers in (({}, {}), ({"since": cursor}, {}), ({}, {"If-None-Match": "*"}),
                                    ({"since": cursor}, {"If-None-Match": "*"})):
                with self.subTest(params=params, headers=headers):
                    res = self._get(client, "/v2/events", params=params, headers=headers)
                    self.assertEqual(res.status_code, 503)
                    self.assertEqual(res.json()["detail"]["code"], "store_unavailable")
                    self.assertNotIn(str(home), res.text)

    def test_v2_gets_write_nothing_spawn_nothing_and_kick_nothing(self):
        with isolated_hermes_home() as home:
            api, client = _client()
            _decide(client)
            _card(home, "t_1", "ws-a")
            data = home / "plugin-data" / "factonio"
            (data / "pr-gates").mkdir(parents=True, exist_ok=True)
            (data / "pr-gates" / "acme__1.json").write_text("{}", encoding="utf-8")
            (data / "repos.json").write_text("{}", encoding="utf-8")
            (data / "harness_approvals.json").write_text('{"approvals": {}}', encoding="utf-8")
            before, threads = _snapshot(home), {t.ident for t in threading.enumerate()}
            boom = mock.Mock(side_effect=AssertionError("side effect on a /v2 GET"))
            with mock.patch("subprocess.Popen", boom), mock.patch.object(api, "_kick_summary_drainer", boom), \
                    mock.patch.object(api, "_kick_gate_refresh", boom), \
                    mock.patch.object(api._repos, "kick_gate_refresh_if_due", boom):
                cursor = self._get(client, "/v2/events").json()["cursor"]
                for _ in range(3):
                    self.assertEqual(self._get(client, "/v2/events", params={"since": cursor}).status_code, 200)
                    self.assertEqual(self._get(client, "/v2/meta/taxonomy").status_code, 200)
            after = _snapshot(home)
            # SQLite's own -wal / -shm sidecars may be reclaimed on close; every data file stays byte-identical.
            self.assertEqual({k for k in set(before) | set(after) if before.get(k) != after.get(k)
                              and not k.endswith(("-wal", "-shm"))}, set())
            self.assertIn("plugin-data/factonio/trail.db", after)
            self.assertEqual(leaked_threads(threads), [])
            boom.assert_not_called()


# --- POST /v2/refresh -----------------------------------------------------------------------------------------


class TestV2Refresh(unittest.TestCase):
    URL = f"{API}/v2/refresh"

    def _seeded(self, home: Path) -> None:
        from tests._mechanical_verify import _register
        from tests.test_mechanical_verify_dashboard import _seed_change_cards

        _register(home)
        _seed_change_cards(home)

    def test_bare_refresh_kicks_only_the_summary_drainer(self):
        with isolated_hermes_home():
            api, client = _client()
            with mock.patch.object(api._repos, "kick_gate_refresh_if_due") as gate:
                res = client.post(self.URL, json={})
                self.assertEqual((res.status_code, res.json()), (202, {"summaries_kicked": False,
                                                                        "gate_refresh_kicked": False}))
                with mock.patch.object(api._summaries, "kick_drainer_if_pending", return_value=object()):
                    self.assertEqual(client.post(self.URL, json={}).json()["summaries_kicked"], True)
                with mock.patch.object(api._summaries, "kick_drainer_if_pending", side_effect=RuntimeError("no")):
                    self.assertEqual(client.post(self.URL, json={}).json()["summaries_kicked"], False)
            gate.assert_not_called()
            api._schemas.V2RefreshResponse.model_validate(res.json())

    def test_workstream_refresh_kicks_its_open_unmerged_remote_changes(self):
        from factonio import trail
        from tests.test_mechanical_verify_dashboard import GATE_HEAD

        with isolated_hermes_home() as home:
            self._seeded(home)
            trail.log_decision("land_change", workstream="ws-ci", repo_slug="acme-sample", phase="merge",
                               why="merged", evidence={"change_id": 8, "repo": "acme/sample"}, result="merged")
            api, client = _client()
            for started, kicked in ((object(), True), (None, False)):
                with self.subTest(started=started), \
                        mock.patch.object(api._repos, "kick_gate_refresh_if_due", return_value=started) as gate:
                    res = client.post(self.URL, json={"workstream": "ws-ci"})
                    self.assertEqual((res.status_code, res.json()["gate_refresh_kicked"]), (202, kicked))
                    gate.assert_called_once()
                    targets = {t["change_id"]: t for t in gate.call_args.args[0]}
            self.assertEqual(sorted(targets), [7, 8])
            self.assertEqual((targets[7]["forge"], targets[7]["repo_slug"], targets[7]["head_sha"],
                              targets[7]["merged"], targets[8]["merged"]),
                             ("github", "acme-sample", GATE_HEAD, False, True))

    def test_returns_at_once_while_the_forge_is_slow_and_writes_nothing(self):
        import importlib

        with isolated_hermes_home() as home:
            self._seeded(home)
            api, client = _client()
            refresher = importlib.import_module(api._repos.kick_gate_refresh_if_due.__module__)
            release = threading.Event()
            slow = mock.Mock(side_effect=lambda *a, **k: release.wait(10))
            before = _snapshot(home)
            boom = mock.Mock(side_effect=AssertionError("synchronous spawn"))
            try:
                with mock.patch.object(refresher, "refresh_change_gate", slow), mock.patch("subprocess.Popen", boom):
                    start = time.monotonic()
                    res = client.post(self.URL, json={"workstream": "ws-ci"})
                    elapsed = time.monotonic() - start
                    after = _snapshot(home)
                    worker = refresher._WORKER["thread"]
                    self.assertTrue(slow.called or (worker is not None and worker.is_alive()))
            finally:
                release.set()
                if refresher._WORKER["thread"] is not None:
                    refresher._WORKER["thread"].join(10)
        self.assertEqual((res.status_code, res.json()["gate_refresh_kicked"]), (202, True))
        self.assertLess(elapsed, 1.0)
        boom.assert_not_called()
        self.assertEqual({k for k in set(before) | set(after) if before.get(k) != after.get(k)
                          and not k.endswith(("-wal", "-shm"))}, set())

    def test_invalid_bodies_are_v2_422s(self):
        with isolated_hermes_home():
            api, client = _client()
            raw = [(b"{", "application/json"), (b"\xff\xfe", "application/json"), (b"", "application/json"),
                   (b"{}", "text/plain"), (b"null", "application/json")]
            bodies: list[Any] = [[], "x", 1, True, {"workstream": "ws", "extra": 1}, {"workstreams": "ws"},
                                 {"workstream": ""}, {"workstream": " "}, {"workstream": 1}, {"workstream": None},
                                 {"workstream": ["ws"]}, {"workstream": "a/b"}, {"workstream": "../x"},
                                 {"workstream": "has space"}, {"workstream": "x" * 200}, {"workstream": "a\x00b"},
                                 {"workstream": "-ws"}]
            with mock.patch.object(api._repos, "kick_gate_refresh_if_due") as gate:
                responses = [client.post(self.URL, content=b, headers={"Content-Type": t}) for b, t in raw]
                responses += [client.post(self.URL, json=b) for b in bodies]
                responses.append(client.post(self.URL, json={}, params={"x": "1"}))
            gate.assert_not_called()
            for res in responses:
                with self.subTest(body=res.request.content):
                    self.assertEqual(res.status_code, 422, res.text)
                    self.assertEqual(res.json()["detail"]["code"], "invalid_request")
                    api._schemas.V2Error.model_validate(res.json())
                    self.assertNotIn("has space", res.text)

    def test_unknown_or_archived_workstream_is_404_and_a_bad_store_is_503(self):
        with isolated_hermes_home() as home:
            api, client = _client()
            _card(home, "t_live", "ws-live")
            _card(home, "t_gone", "ws-gone")
            with _kanban(home) as conn:
                conn.execute("UPDATE tasks SET status = 'archived' WHERE id = 't_gone'")
            with mock.patch.object(api._repos, "kick_gate_refresh_if_due", return_value=None) as gate:
                self.assertEqual(client.post(self.URL, json={"workstream": "ws-live"}).status_code, 202)
                for name in ("ws-gone", "ws-none"):
                    with self.subTest(workstream=name):
                        res = client.post(self.URL, json={"workstream": name})
                        self.assertEqual((res.status_code, res.json()["detail"]["code"]), (404, "not_found"))
                repos = home / "plugin-data" / "factonio" / "repos.json"
                repos.parent.mkdir(parents=True, exist_ok=True)
                repos.write_text("{not json", encoding="utf-8")
                res = client.post(self.URL, json={"workstream": "ws-live"})
                self.assertEqual((res.status_code, res.json()["detail"]["code"]), (503, "store_unavailable"))
                repos.unlink()
                (home / "kanban.db").write_bytes(b"\x00garbage" * 512)
                res = client.post(self.URL, json={"workstream": "ws-live"})
                self.assertEqual((res.status_code, res.json()["detail"]["code"]), (503, "store_unavailable"))
                self.assertNotIn(str(home), res.text)
                self.assertEqual(client.post(self.URL, json={}).status_code, 202)
            self.assertEqual(gate.call_count, 1)


if __name__ == "__main__":
    unittest.main()
