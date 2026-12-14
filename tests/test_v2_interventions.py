"""`GET /v2/inbox` ``intervention``: the pure core of `projections/interventions.py` (request validation, run-id
binding, briefs, draft-only responses) and its thin read shell `projections/intervention_reads.py` over real Kanban
and Trail stores (structured / legacy / unavailable / role-drift blocker / parked / gate items, the answered-then-
parked replay, constant query count). Every fixture is synthetic.

The Hypothesis property runs where Hypothesis is installed (`tests/property_tests.py` imports it for the required
`property-tests` hook); everything else needs only the Hermes venv."""

from __future__ import annotations

import contextlib
import copy
import importlib.util
import json
import sqlite3
import sys
import unittest
from typing import Any, Iterator, Optional
from unittest import mock

from tests import test_v2_inbox as ti
from tests import test_v2_workstreams as fx
from tests._env import PLUGIN_ROOT

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.projections import inbox, interventions as iv, taxonomy  # noqa: E402
from factonio.projections import workstreams as ws  # noqa: E402

given, settings, st = fx.given, fx.settings, fx.st
_HAS_API = all(importlib.util.find_spec(name) is not None for name in ("fastapi", "pydantic"))

OPTIONS = [{"id": "restart-1x", "label": "Restart at 1x only", "consequence": "One contract, about 20 seconds."},
           {"id": "restart-2x", "label": "Restart at 1x and 2x, rebuild at 1x",
            "consequence": "Three contracts and about 70 seconds per run. Covers a loaded host."},
           {"id": "all-four", "label": "Restart and rebuild at 1x and 2x", "consequence": "Four contracts."}]
LONG_WHY = ("The journey contract can only gate the cases it names. " * 10).strip()[:600]


def _request(run_id: int = 1, **kw: Any) -> dict[str, Any]:
    body = {"schema": 1, "run_id": run_id, "kind": "decision", "headline": "Which cold cases must stay under 2 s?",
            "why": LONG_WHY, "options": copy.deepcopy(OPTIONS),
            "recommendation": {"option_id": "restart-2x", "why": "It covers the two common cases and passes today."},
            "attempts": [{"what": "Ran the cold probe", "result": "Rebuild 2x took 2.4 s"}],
            "evidence": [{"label": "Probe", "detail": "20 samples per case"}]}
    body.update(kw)
    return body


def _row(decision: str, evidence: Any, *, superseded: bool = False, ts_ms: int = 5_000) -> dict[str, Any]:
    return {"id": f"d_{decision}_{ts_ms}", "decision": decision, "evidence": evidence, "superseded": superseded,
            "ts_ms": ts_ms}


def _block(run_id: Optional[int], rows: list[dict[str, Any]], *, kind: str = "blocked", replies: int = 0,
           **payload: Any) -> dict[str, Any]:
    return {"reason": payload.get("reason"), "replies_since": replies, "rows": rows,
            "event": {"id": 9, "run_id": run_id, "kind": kind, "payload": payload, "created_ms": 1}}


def _brief(block: Optional[dict[str, Any]], status: str = "blocked", reason: Any = "Which cases?",
           context: Optional[str] = "Which cases?", roots: tuple[str, ...] = ()) -> dict[str, Any]:
    return iv.reply_brief(status, "t_d1", "Define: cold budget", block, reason, context, roots)


def _validate(item: dict[str, Any]) -> None:
    ti._schemas().InterventionV2.model_validate(item)


# --- pure core -----------------------------------------------------------------------------------------------------


class TestValidateRequest(unittest.TestCase):
    def test_a_valid_decision_and_blocker_fold_whitespace(self):
        request, errors = iv.validate_request(_request(headline="  Which\tcold\n cases?  "))
        self.assertEqual((errors, request["headline"], len(request["options"])), ([], "Which cold cases?", 3))
        blocker, errors = iv.validate_request(_request(kind="blocker", options=[], recommendation=None))
        self.assertEqual((errors, blocker["options"], blocker["recommendation"]), ([], [], None))

    def test_each_failed_field_is_named_and_nothing_is_coerced(self):
        cases = {
            "run_id": _request(run_id="1"), "kind": _request(kind="question"), "headline": _request(headline=" "),
            "why": _request(why="x" * 601), "options": _request(options=OPTIONS[:1]),
            "options[].id": _request(options=[{**OPTIONS[0], "id": "Bad Id"}, OPTIONS[1]]),
            "recommendation.option_id": _request(recommendation={"option_id": "nope", "why": "w"}),
            "attempts": _request(attempts=[{"what": "x"}] * 9), "nul": _request(headline="a\x00b"),
            "extra": {**_request(), "secret": 1}, "bool run": _request(run_id=True), "zero run": _request(run_id=0),
            "blocker options": _request(kind="blocker", recommendation=None)}
        for name, raw in cases.items():
            with self.subTest(name=name):
                request, errors = iv.validate_request(raw)
                self.assertIsNone(request)
                self.assertTrue(errors and all(":" in e for e in errors), errors)
        self.assertEqual(iv.validate_request(_request(schema=2)), (None, ["schema: must be 1"]))
        self.assertEqual(iv.validate_request(_request(schema=True))[1], ["schema: must be 1"])
        self.assertEqual(iv.validate_request([])[1], ["request: an object"])


class TestInterventionProducerCore(unittest.TestCase):
    """Producer side (pure): a tool call becomes a run-bound request, and when a ``kanban_block`` is refused."""

    def _args(self, **kw: Any) -> dict[str, Any]:
        return {k: v for k, v in _request(**kw).items() if k not in ("schema", "run_id")}

    def test_tool_args_bind_the_run_and_refuse_runtime_keys_and_barrier_terms(self):
        request, errors = iv.request_from_args(self._args(), 7)
        assert request is not None
        self.assertEqual((errors, request["run_id"], request["schema"]), ([], 7, 1))
        self.assertEqual(iv.validate_request(request), (request, []))
        for key in ("run_id", "schema"):
            self.assertEqual(iv.request_from_args({**self._args(), key: 7}, 7),
                             (None, [f"{key}: bound from the worker run; do not supply it"]))
        leak = self._args(why="Compare with holdout/s1.md first", evidence=[{"label": "x", "detail": "holdout dir"}])
        self.assertEqual(iv.request_from_args(leak, 7)[1], ["why: names a restricted scenario term; rephrase it",
                                                            "evidence[0].detail: names a restricted scenario term; "
                                                            "rephrase it"])
        self.assertEqual(iv.request_from_args({**self._args(), "card_id": "t_other"}, 7)[1], ["card_id: unknown field"])
        self.assertEqual(iv.request_from_args(None, 7), (None, ["request: an object"]))
        self.assertIn("options: a decision has 2..6 options", iv.request_from_args(self._args(options=[]), 7)[1])

    def test_current_request_is_the_newest_unsuperseded_row_of_this_card_and_run(self):
        def row(rid: str, card: str = "t_a", run: Any = 3, decision: str = "intervention_request",
                superseded: bool = False) -> dict[str, Any]:
            return {"id": rid, "card_id": card, "decision": decision, "is_superseded": superseded,
                    "evidence": {"run_id": run}}

        others = [row("d_card", card="t_b"), row("d_run", run=2), row("d_str", run="3"), row("d_old", superseded=True),
                  row("d_note", decision="note"), {"id": "d_bad", "card_id": "t_a", "decision": "intervention_request",
                                                   "evidence": None}]
        self.assertIsNone(iv.current_request_id(others, "t_a", 3))
        self.assertEqual(iv.current_request_id([*others, row("d_new"), row("d_older")], "t_a", 3), "d_new")

    def test_a_request_window_is_the_live_run_or_that_runs_own_needs_input_block(self):
        def card(status: str = "blocked", current: Any = None) -> dict[str, Any]:
            return {"status": status, "current_run_id": current}

        def block(run: Any = 4, kind: str = "blocked", block_kind: Any = "needs_input") -> dict[str, Any]:
            return {"kind": kind, "run_id": run, "payload": {"kind": block_kind, "reason": "r"}}

        window = iv.request_window
        self.assertEqual(window(card("running", 4), None, 4, 4), "running")
        self.assertEqual(window(card("running", 4), block(), 4, 4), "running")
        self.assertEqual(window(card(), block(), 4, 4), "blocked")
        self.assertEqual(window(card("triage"), block(kind="block_loop_detected"), 4, 4), "blocked")
        refused = {"another live run": (card("running", 5), block(), 5, 4),
                   "stale block": (card(), block(3), 4, 4), "stale run": (card(), block(), 5, 4),
                   "string run": (card(), block("4"), 4, 4), "no block": (card(), None, 4, 4),
                   "unrelated block": (card(), block(block_kind="capability"), 4, 4),
                   "untyped block": (card(), block(block_kind=None), 4, 4),
                   "bad payload": (card(), {"kind": "blocked", "run_id": 4, "payload": None}, 4, 4),
                   "resumed": (card("ready"), block(), 4, 4), "closed": (card("done"), block(), 4, 4),
                   "archived": (card("archived"), block(), 4, 4),
                   "kind mismatch": (card("triage"), block(), 4, 4),
                   "loop vs blocked": (card(), block(kind="block_loop_detected"), 4, 4),
                   "run still set": (card("blocked", 4), block(), 4, 4), "no latest run": (card(), block(), None, 4)}
        for name, args in refused.items():
            self.assertIsNone(window(*args), name)

    def test_run_ids_parse_strictly(self):
        for raw, want in (("12", 12), (" 3 ", 3), ("0", None), ("-1", None), ("1.0", None), ("", None), (None, None),
                          (5, None), ("\u0663", None)):
            self.assertEqual(iv.parse_run_id(raw), want, raw)
        self.assertTrue(iv.factonio_card(["factonio:build"]) and iv.factonio_card([" Factonio:Define"]))
        self.assertFalse(iv.factonio_card(["other:build", "factonio"]) or iv.factonio_card([]))

    def test_handoff_refuses_at_most_twice_and_never_with_an_exemption(self):
        due = iv.handoff_check_due
        self.assertTrue(due("needs_input", 4, drift_refused=False, refusals=0))
        self.assertTrue(due("needs_input", 4, drift_refused=False, refusals=1))
        for kind, run, drift, n in (("needs_input", 4, False, 2), ("needs_input", None, False, 0),
                                    ("needs_input", 4, True, 0), ("capability", 4, False, 0), (None, 4, False, 0),
                                    ("transient", 4, False, 0), ("dependency", 4, False, 0)):
            self.assertFalse(due(kind, run, drift_refused=drift, refusals=n), (kind, run, drift, n))
        first = iv.decide_block_handoff(due=True, factonio=True, has_request=False, refusals=0)
        last = iv.decide_block_handoff(due=True, factonio=True, has_request=False, refusals=1)
        assert first is not None and last is not None
        self.assertTrue(first.startswith("BLOCKED: kanban_block needs_input handoff (1 of 2): "))
        self.assertTrue(last.startswith("BLOCKED: kanban_block needs_input handoff (2 of 2): "))
        self.assertIn("factonio_request_intervention", first)
        self.assertNotIn("last refusal", first)
        self.assertTrue(last.endswith("This is the last refusal: a further kanban_block proceeds without a request."))
        for kw in ({"due": False, "factonio": True, "has_request": False},
                   {"due": True, "factonio": False, "has_request": False},
                   {"due": True, "factonio": True, "has_request": True}):
            self.assertIsNone(iv.decide_block_handoff(refusals=0, **kw), kw)


class TestBindAndBrief(unittest.TestCase):
    def test_structured_decision_serves_every_option_unclipped_with_drafts(self):
        brief = _brief(_block(7, [_row("intervention_request", _request(7))], reason="x" * 500),
                       reason="x" * 500, context="x" * 199 + "…")
        _validate(brief)
        self.assertEqual((brief["type"], brief["provenance"], brief["why"], brief["message_clipped"]),
                         ("decision", "structured", LONG_WHY, True))
        self.assertEqual([(o["id"], o["consequence"], o["recommended"]) for o in brief["options"]],
                         [(o["id"], o["consequence"], o["id"] == "restart-2x") for o in OPTIONS])
        self.assertEqual(brief["recommendation"]["option_id"], "restart-2x")
        self.assertEqual([r["id"] for r in brief["responses"]], [o["id"] for o in OPTIONS])
        for response, option in zip(brief["responses"], OPTIONS, strict=True):
            self.assertIn("t_d1", response["draft"])
            self.assertIn(option["label"], response["draft"])
            self.assertEqual(response["effect"], iv.EFFECT)
        self.assertIn("Nothing is sent or changed until you send it", iv.EFFECT)
        self.assertEqual(iv.sentence(brief), "A worker needs your decision to continue.")

    def test_no_bound_request_is_a_legacy_message_with_one_generic_draft(self):
        for block in (None, _block(None, [_row("intervention_request", _request(1))]),
                      _block(2, [_row("intervention_request", _request(1))]),
                      _block(1, [_row("intervention_request", _request(1), superseded=True)]),
                      _block(1, [_row("note", {"run_id": 1})])):
            with self.subTest(block=block):
                brief = _brief(block)
                _validate(brief)
                self.assertEqual((brief["type"], brief["provenance"], brief["headline"], brief["options"],
                                  brief["recommendation"], [r["id"] for r in brief["responses"]]),
                                 ("message", "legacy", None, [], None, ["reply"]))
                self.assertIn("t_d1", brief["responses"][0]["draft"])
        self.assertNotIn("reply", iv.sentence(_brief(None)).replace("left a message", ""))

    def test_unavailable_reasons(self):
        cases = {"unsupported_schema": _request(1, schema=2), "invalid_request": _request(1, headline=""),
                 "withheld": _request(1, why="Read the holdout scenario first")}
        for reason, request in cases.items():
            with self.subTest(reason=reason):
                brief = _brief(_block(1, [_row("intervention_request", request)]))
                _validate(brief)
                self.assertEqual((brief["type"], brief["provenance"], brief["unavailable_reason"], brief["options"]),
                                 ("message", "unavailable", reason, []))
        withheld = _brief(_block(1, [_row("intervention_request", _request(1, why="See /srv/x/notes.md"))]),
                          roots=("/srv/x",))
        self.assertEqual(withheld["unavailable_reason"], "withheld")

    def test_withheld_supporting_text_withholds_the_whole_request(self):
        attempt, evidence = {"what": "Ran the cold probe", "result": "Rebuild 2x took 2.4 s"}, {"label": "Probe",
                                                                                                 "detail": "20 runs"}
        cases = {"attempts[].what": {"attempts": [{**attempt, "what": "[redacted]"}]},
                 "attempts[].result": {"attempts": [attempt, {**attempt, "result": "See the holdout scenario"}]},
                 "evidence[].label": {"evidence": [{**evidence, "label": "[redacted]"}]},
                 "evidence[].detail": {"evidence": [{**evidence, "detail": "Log at /srv/x/run.log"}]},
                 "blocker attempts[].what": {"kind": "blocker", "options": [], "recommendation": None,
                                             "attempts": [{**attempt, "what": "[redacted]"}]}}
        for name, kw in cases.items():
            with self.subTest(field=name):
                brief = _brief(_block(1, [_row("intervention_request", _request(1, **kw))]), roots=("/srv/x",))
                _validate(brief)
                self.assertEqual((brief["type"], brief["provenance"], brief["unavailable_reason"], brief["headline"],
                                  brief["options"], brief["recommendation"], [r["id"] for r in brief["responses"]]),
                                 ("message", "unavailable", "withheld", None, [], None, ["reply"]))
        complete = _brief(_block(1, [_row("intervention_request", _request(1, attempts=[attempt] * 8,
                                                                          evidence=[evidence] * 8))]))
        self.assertEqual((complete["type"], complete["provenance"]), ("decision", "structured"))

    def test_role_drift_is_a_blocker_without_reply_wording_or_host_paths(self):
        drift = {"run_id": 3, "copies": False, "checkouts": [{"repo": "acme-api", "files": ["AGENTS.md", "README.md"]}]}
        brief = _brief(_block(3, [_row("intervention_request", _request(3)), _row("role_drift", drift, ts_ms=9_000)],
                              kind="block_loop_detected", recurrences=2, limit=2), status="triage")
        _validate(brief)
        self.assertEqual((brief["type"], brief["provenance"], brief["responses"], brief["options"]),
                         ("blocker", "structured", [], []))
        self.assertEqual(brief["condition"], {"code": "role_drift", "reported_ms": 9_000, "check": "not_checked",
                                              "checked_ms": None, "repo": "acme-api",
                                              "facts": ["AGENTS.md", "README.md"]})
        self.assertEqual(brief["parked"], {"code": "block_loop", "recurrences": 2, "limit": 2})
        self.assertEqual(iv.sentence(brief), "A guard stopped this card. No one is waiting for an answer.")
        for copies in (False, True):
            drifted = _brief(_block(3, [_row("role_drift", {**drift, "copies": copies})]))
            text = json.dumps({**drifted, "sentence": iv.sentence(drifted)}).lower()
            for word in ("reply", "discard", "revert", "delete", "while ", "every tool call", "cannot continue"):
                self.assertNotIn(word, text)  # no reply wording; never states the reported files as current
            self.assertIn("reported", drifted["headline"])
            self.assertIn("not been re-checked", drifted["why"])
        unknown = _brief(_block(3, [_row("role_drift", {**drift, "checkouts": [{"repo": None, "files": []}]})]))
        self.assertIsNone(unknown["condition"]["repo"])
        copies = _brief(_block(3, [_row("role_drift", {**drift, "copies": True})]))
        self.assertIsNone(copies["condition"]["repo"])

    def test_role_drift_serves_every_safe_reported_name_whole_and_in_order(self):
        names = [f"f{n}.md" for n in range(21)]
        long_name = "docs/" + "/".join(["nested-directory"] * 20) + "/notes.md"  # > TEXT_MAX_CHARS
        checkouts = [{"repo": "acme-api", "files": names[:7]}, {"repo": "acme-api", "files": names[7:14]},
                     {"repo": "acme-api", "files": names[14:] + [long_name, "/home/u/.hermes/x.md",
                                                                 "/srv/r/leak.md", "holdout/s.md"]}]
        brief = _brief(_block(3, [_row("role_drift", {"run_id": 3, "checkouts": checkouts})]), roots=("/srv/r",))
        _validate(brief)
        self.assertEqual(brief["condition"]["repo"], "acme-api")
        self.assertEqual(brief["condition"]["facts"], names + [long_name])  # f20.md and the long name kept whole
        for size in (19, 20, 21):
            boundary = _brief(_block(3, [_row("role_drift", {"run_id": 3, "checkouts": [
                {"repo": "acme-api", "files": names[:size]}]})]))
            self.assertEqual(boundary["condition"]["facts"], names[:size])

    def test_nested_checkouts_attribute_to_the_deepest_registered_root_whatever_the_slug_order(self):
        from factonio.projections.intervention_reads import _repo_of
        for outer, inner in (("a-outer", "z-inner"), ("z-outer", "a-inner")):
            registry = {outer: {"path": "/repos/project"}, inner: {"path": "/repos/project/vendor/inner/"}}
            for reg in (registry, dict(reversed(list(registry.items())))):
                self.assertEqual(_repo_of("/repos/project/vendor/inner", reg), inner)
                self.assertEqual(_repo_of("/repos/project/vendor/inner/.worktrees/t_1", reg), inner)
                self.assertEqual(_repo_of("/repos/project/.worktrees/t_1", reg), outer)
                self.assertEqual(_repo_of("/repos/project/vendor/innerx", reg), outer)
                self.assertIsNone(_repo_of("/repos/other", reg))
        tied = {"a": {"path": "/repos/project"}, "b": {"path": "/repos/project/"}, "c": {"path": "/repos"}}
        self.assertIsNone(_repo_of("/repos/project/.worktrees/t_1", tied))
        self.assertEqual(_repo_of("/repos/x", tied), "c")
        for bad in (None, "", "repos/project", 3):
            self.assertIsNone(_repo_of(bad, tied))

    def test_parked_whatever_the_type_and_replies_since(self):
        for block in (None, _block(1, [_row("intervention_request", _request(1))], replies=2)):
            brief = _brief(block, status="triage")
            self.assertEqual(brief["parked"]["code"], "block_loop")
        self.assertIsNone(_brief(None)["parked"])
        self.assertEqual(_brief(_block(1, [], replies=4))["replies_since"], 4)
        self.assertEqual(_brief(_block(1, [], replies=-1))["replies_since"], 0)

    def test_gate_briefs_are_projected(self):
        for kind in ("approve_design", "publish_change", "land_change", "review_rejection", "approve_harness"):
            brief = iv.gate_brief(kind, "Land #352", "acme/api")
            _validate(brief)
            self.assertEqual((brief["type"], brief["provenance"], brief["headline"], brief["responses"]),
                             ("gate", "projected", "Land #352", []))
        self.assertIn("acme/api", iv.gate_brief("land_change", "t", "acme/api")["who_can_act"])

    def test_taxonomy_lists_the_types_and_reserved_decisions(self):
        self.assertEqual(iv.TYPES, ("decision", "blocker", "gate", "message"))
        self.assertEqual(taxonomy.taxonomy_payload()["intervention_types"][0], {"code": "decision", "label": "Decision"})
        for code in ("intervention_request", "blocker_recheck"):
            self.assertEqual(taxonomy.classify(code).category, "system")
        self.assertEqual(dict(taxonomy.INBOX_KINDS)["reply_blocked"], "Blocked card")


@unittest.skipIf(given is None, "Hypothesis is not installed (the property-tests hook runs these)")
class TestInterventionProperties(unittest.TestCase):
    if given is not None:
        @settings(max_examples=150, deadline=None, derandomize=True, database=None)
        @given(st.integers(1, 6), st.lists(st.tuples(st.integers(1, 6), st.booleans(),
                                                     st.sampled_from(("intervention_request", "role_drift", "note"))),
                                           max_size=6))
        def test_a_request_never_binds_across_runs(self, current, rows):
            trail = [_row(d, _request(run) if d != "role_drift" else {"run_id": run, "checkouts": []}, superseded=s,
                          ts_ms=i) for i, (run, s, d) in enumerate(rows)]
            bound = iv.bind({"run_id": current}, trail)
            eligible = [r for r in trail if r["decision"] in iv.BOUND_DECISIONS and not r["superseded"]
                        and r["evidence"]["run_id"] == current]
            self.assertEqual(bound is None, not eligible)
            if bound is not None:
                self.assertEqual(bound["evidence"]["run_id"], current)
            brief = _brief(_block(current, trail))
            if not eligible:
                self.assertEqual((brief["type"], brief["provenance"]), ("message", "legacy"))
            if _HAS_API:  # the property-tests hook runs without fastapi / pydantic; the Hermes venv round-trips
                self.assertEqual(ti._schemas().InterventionV2.model_validate(brief).model_dump(mode="json"), brief)


# --- read shell over real stores -----------------------------------------------------------------------------------


@contextlib.contextmanager
def _store() -> Iterator[Any]:
    from hermes_cli.kanban_db_connect import connect_closing

    with ti._home() as home:
        with connect_closing(db_path=home / "kanban.db") as conn:
            yield home, conn


def _seed(home: Any, conn: Any, cid: str, workstream: str = "ws-iv", offset: int = 0) -> int:
    """A ready Define card, claimed: returns its run id."""
    from hermes_cli import kanban_db

    ti._insert(home, workstream, [{"id": cid, "title": f"[define] {cid}", "status": "ready",
                                   "skill": "factonio:define", "offset": offset}])
    return int(kanban_db.claim_task(conn, cid).current_run_id)


def _items(**params: Any) -> dict[str, dict[str, Any]]:
    api, client = fx._client()
    res = client.get(f"{fx.API}/v2/inbox", params=params)
    assert res.status_code == 200, res.text
    body = api._schemas.InboxResponse.model_validate(res.json()).model_dump(mode="json")
    return {i["card_id"]: i for i in body["items"] if i["kind"] == "reply_blocked"}


class TestInterventionRoutes(unittest.TestCase):
    def test_answered_then_parked_role_drift_never_resurfaces_the_old_choice(self):
        from factonio import trail
        from hermes_cli import kanban_db

        with _store() as (home, conn):
            run1 = _seed(home, conn, "t_cold")
            trail.log_decision("intervention_request", card_id="t_cold", workstream="ws-iv", actor="worker",
                               why="ask", result="recorded", evidence=_request(run1))
            reason = "Which cold cases must stay under 2 s? " + "Options 2 and 3 are in the comment. " * 12
            self.assertTrue(kanban_db.block_task(conn, "t_cold", reason=reason, kind="needs_input"))
            first = _items()["t_cold"]
            self.assertEqual((first["intervention"]["type"], first["intervention"]["provenance"],
                              first["sentence"]), ("decision", "structured", iv.SENTENCES["decision"]))
            self.assertTrue(first["intervention"]["message_clipped"])
            kanban_db.add_comment(conn, "t_cold", "tozes", "Restart at 1x and 2x, rebuild at 1x.")
            kanban_db.add_comment(conn, "t_cold", "factonio", "worker note")  # the assignee: not a reply
            self.assertEqual(_items()["t_cold"]["intervention"]["replies_since"], 1)
            self.assertTrue(kanban_db.unblock_task(conn, "t_cold"))
            run2 = int(kanban_db.claim_task(conn, "t_cold").current_run_id)
            trail.log_decision("role_drift", card_id="t_cold", workstream="ws-iv", actor="worker", phase="define",
                               result="blocked", why="drift", evidence={
                                   "run_id": run2, "total": 2,
                                   "checkouts": [{"path": str(home / "dev" / "sample"), "files": ["AGENTS.md",
                                                                                                  "README.md"],
                                                  "count": 2}]})
            self.assertTrue(kanban_db.block_task(conn, "t_cold", reason=f"role_drift: {home}/dev/sample: AGENTS.md",
                                                 kind="needs_input"))
            ti._register(home)
            item = _items()["t_cold"]
            brief = item["intervention"]
            self.assertEqual((brief["type"], brief["options"], brief["recommendation"], brief["responses"]),
                             ("blocker", [], None, []))
            self.assertEqual((brief["condition"]["code"], brief["condition"]["check"], brief["condition"]["repo"],
                              brief["condition"]["facts"]), ("role_drift", "not_checked", "acme-sample",
                                                             ["AGENTS.md", "README.md"]))
            self.assertEqual(brief["parked"], {"code": "block_loop", "recurrences": 2, "limit": 2})
            self.assertEqual((item["sentence"], item["needs_you"], item["actions"]),
                             (iv.SENTENCES["blocker"], True, []))
            self.assertFalse((home / "dev" / "sample" / "AGENTS.md").exists())  # the checkout is clean now
            for text in (item["sentence"], brief["headline"], brief["why"]):
                self.assertNotIn("reply", text.lower())
                self.assertNotIn("while tracked files are modified", text.lower())
            body = json.dumps(item)
            for old in ("restart-2x", "Restart at 1x", "cold cases"):
                self.assertNotIn(old, body)
            self.assertNotIn(str(home), body)

    def test_every_reported_name_of_three_checkouts_is_served_through_the_api(self):
        from factonio import trail
        from hermes_cli import kanban_db

        long_name = "docs/" + "/".join(["nested-directory"] * 20) + "/notes.md"
        with _store() as (home, conn):
            ti._register(home)
            local = home / "dev" / "sample"
            paths = [local, local / ".worktrees" / "t_a", local / ".worktrees" / "t_b"]
            expected = {}
            for cid, size in (("t_d20", 20), ("t_d21", 21)):
                run = _seed(home, conn, cid, offset=size)
                names = [f"f{n}.md" for n in range(size)] + ([long_name, f"{local}/AGENTS.md"] if size > 20 else [])
                thirds = [names[:7], names[7:14], names[14:]]
                trail.log_decision("role_drift", card_id=cid, workstream="ws-iv", actor="worker", phase="define",
                                   result="blocked", why="drift", evidence={"run_id": run, "checkouts": [
                                       {"path": str(p), "files": f, "count": len(f)} for p, f in zip(paths, thirds, strict=True)]})
                self.assertTrue(kanban_db.block_task(conn, cid, reason="role_drift", kind="needs_input"))
                expected[cid] = [n for n in names if str(home) not in n]
            items = _items()
            for cid, names in expected.items():
                condition = items[cid]["intervention"]["condition"]
                self.assertEqual((condition["repo"], condition["facts"]), ("acme-sample", names))
                self.assertNotIn(str(home), json.dumps(items[cid]))
            self.assertEqual(items["t_d21"]["intervention"]["condition"]["facts"][20:], ["f20.md", long_name])

    def test_legacy_unavailable_and_gate_items_keep_lanes_ids_counts_and_actions(self):
        from factonio import trail
        from hermes_cli import kanban_db

        with _store() as (home, conn):
            ti._seed_mixed(home)
            before = fx._client()[1].get(f"{fx.API}/v2/inbox").json()
            runs = {cid: _seed(home, conn, cid, "ws-un", i + 10) for i, cid in enumerate(("t_bad", "t_v2"))}
            trail.log_decision("intervention_request", card_id="t_bad", actor="worker", result="recorded",
                               why="w", evidence=_request(runs["t_bad"], options=[]))
            trail.log_decision("intervention_request", card_id="t_v2", actor="worker", result="recorded",
                               why="w", evidence=_request(runs["t_v2"], schema=2))
            for cid in runs:
                self.assertTrue(kanban_db.block_task(conn, cid, reason="Which one?", kind="needs_input"))
            body = fx._client()[1].get(f"{fx.API}/v2/inbox").json()
            items = {i["card_id"]: i for i in body["items"]}
            self.assertEqual({c: items[c]["intervention"]["unavailable_reason"] for c in runs},
                             {"t_bad": "invalid_request", "t_v2": "unsupported_schema"})
            legacy = items["t_q"]
            self.assertEqual((legacy["intervention"]["provenance"], legacy["sentence"], legacy["context"]),
                             ("legacy", iv.SENTENCES["message"], "Which queue?"))
            design = items["t_ds"]
            self.assertEqual((design["intervention"]["type"], design["intervention"]["provenance"]),
                             ("gate", "projected"))
            for item in before["items"]:  # every pre-existing item: same lane, actions and fields
                new = {k: v for k, v in items[item["card_id"]].items() if k not in ("intervention", "sentence")}
                self.assertEqual(new, {k: v for k, v in item.items() if k not in ("intervention", "sentence")})
            self.assertEqual(body["summary"]["need_you_count"], before["summary"]["need_you_count"] + 2)
            self.assertEqual(fx._client()[1].get(f"{fx.API}/status").json()["attention"], body["summary"])

    def test_a_barrier_redacted_attempt_stored_in_the_trail_is_served_withheld(self):
        from factonio import trail
        from hermes_cli import kanban_db

        with _store() as (home, conn):
            run = _seed(home, conn, "t_red")
            trail.log_decision("intervention_request", card_id="t_red", workstream="ws-iv", actor="worker",
                               why="ask", result="recorded", evidence=_request(run, attempts=[
                                   {"what": "Read the holdout scenario first", "result": "Not used"}]))
            with sqlite3.connect(trail.trail_db_path()) as tc:
                stored = json.loads(tc.execute("SELECT evidence_json FROM decisions WHERE card_id = 't_red'")
                                    .fetchone()[0])
            self.assertEqual(stored["attempts"][0]["what"], "[redacted]")
            self.assertTrue(kanban_db.block_task(conn, "t_red", reason="Which cases?", kind="needs_input"))
            item = _items()["t_red"]
            brief = item["intervention"]
            self.assertEqual((brief["type"], brief["provenance"], brief["unavailable_reason"], brief["options"],
                              [r["id"] for r in brief["responses"]], item["sentence"]),
                             ("message", "unavailable", "withheld", [], ["reply"], iv.SENTENCES["message"]))
            self.assertNotIn("restart-2x", json.dumps(item))

    def test_workstream_less_cards_and_reserved_names_cannot_be_forged(self):
        from factonio import trail
        from hermes_cli import kanban_db

        with _store() as (home, conn):
            run = _seed(home, conn, "t_loose", "")
            conn.execute("UPDATE tasks SET tenant = NULL WHERE id = 't_loose'")
            conn.commit()
            trail.log_decision("intervention_request", card_id="t_loose", actor="worker", result="recorded",
                               why="w", evidence=_request(run))
            for name in ("intervention_request", " Blocker_Recheck "):
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, "reserved"):
                    trail.log_decision(name, card_id="t_loose", why="forged", evidence=_request(run),
                                       reject_reserved=True)
            self.assertTrue(kanban_db.block_task(conn, "t_loose", reason="Which region?", kind="needs_input"))
            item = _items()["t_loose"]
            self.assertEqual((item["workstream"], item["intervention"]["type"]), (None, "decision"))

    def test_a_list_read_adds_a_constant_number_of_queries(self):
        from hermes_cli import kanban_db

        def traced_connect(statements: list[str]) -> Any:
            real = sqlite3.connect

            def connect(*args: Any, **kw: Any) -> sqlite3.Connection:
                db = real(*args, **kw)
                db.set_trace_callback(lambda sql: statements.append(sql) if any(
                    mark in sql for mark in ("block_loop_detected", "'commented'", "intervention_request")) else None)
                return db
            return connect

        counts = []
        for size in (5, 50):
            with _store() as (home, conn):
                for n in range(size):
                    _seed(home, conn, f"t_n{n}", f"ws-n{n % 3}", n)
                    self.assertTrue(kanban_db.block_task(conn, f"t_n{n}", reason="Which?", kind="needs_input"))
                statements: list[str] = []
                with mock.patch.object(sqlite3, "connect", traced_connect(statements)):
                    self.assertEqual(len(_items()), size)
                counts.append(len(statements))
        self.assertEqual(counts[0], counts[1])
        self.assertGreater(counts[0], 0)


class TestInboxUnchangedBesidesTheBrief(unittest.TestCase):
    def test_every_inbox_item_carries_a_valid_intervention(self):
        views = [ti._view(fx._verified_pr_unit(), meta={"change_gates": [fx._gate()]}),
                 ti._view([fx._card("t_b1", "build", "triage", fx.T0, block_kind="needs_input", block_reason="Q")])]
        body = inbox.build_inbox("global", views, ti._harness_payload(), [], 0)
        ti._schemas().InboxResponse.model_validate(body)
        self.assertEqual({i["kind"]: i["intervention"]["type"] for i in body["items"]},
                         {"land_change": "gate", "reply_blocked": "message", "approve_harness": "gate"})
        self.assertEqual(ws.awaits_reply({"status": "triage", "block_kind": "needs_input"}), True)


if __name__ == "__main__":
    unittest.main()
