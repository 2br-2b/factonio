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
import os
import shlex
import shutil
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
from factonio.projections.served import path_bytes, serve_path  # noqa: E402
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
        self.assertEqual([(r["id"], r["generic"]) for r in brief["responses"]],
                         [*((o["id"], False) for o in OPTIONS), ("reply", True)])
        for response, option in zip(brief["responses"], OPTIONS, strict=False):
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
        drift = {"run_id": 3, "copies": False, "checkouts": [{"repo": "acme-api", "files": ["AGENTS.md", "README.md"],
                                                              "count": 2}]}
        brief = _brief(_block(3, [_row("intervention_request", _request(3)), _row("role_drift", drift, ts_ms=9_000)],
                              kind="block_loop_detected", recurrences=2, limit=2), status="triage")
        _validate(brief)
        self.assertEqual((brief["type"], brief["provenance"], brief["responses"], brief["options"]),
                         ("blocker", "structured", [], []))
        self.assertEqual(brief["condition"], {"code": "role_drift", "reported_ms": 9_000, "check": "not_checked",
                                              "checked_ms": None, "repo": "acme-api",
                                              "facts": ["AGENTS.md", "README.md"], "facts_withheld": 0})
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

    def test_repo_of_names_only_a_registered_root_or_a_worktree_git_lists(self):
        import tempfile

        from factonio.projections.intervention_reads import listed_worktrees, repo_of
        with tempfile.TemporaryDirectory() as tmp:
            outer, inner = os.path.join(tmp, "project"), os.path.join(tmp, "project", "vendor", "inner")
            for root in (outer, inner):
                os.makedirs(os.path.join(root, ".git"))
            _list_worktree(outer, os.path.join(outer, ".worktrees", "t_1"))
            _list_worktree(inner, os.path.join(inner, ".worktrees", "t_1"), relative=True)
            for a, b in (("a-outer", "z-inner"), ("z-outer", "a-inner")):
                registry = {a: {"path": outer}, b: {"path": inner + "/"}}
                for reg in (registry, dict(reversed(list(registry.items())))):
                    self.assertEqual(repo_of(inner, reg), b)
                    self.assertEqual(repo_of(f"{inner}/.worktrees/t_1", reg), b)
                    self.assertEqual(repo_of(f"{outer}/.worktrees/t_1", reg), a)
                    self.assertEqual(repo_of(outer, reg), a)
                    for other in (f"{outer}/vendor", f"{inner}x", f"{outer}/.worktrees/t_2", f"{inner}/.worktrees",
                                  f"{inner}/..", f"{outer}/vendor/../vendor/inner", tmp, "/repos/other"):
                        self.assertIsNone(repo_of(other, reg), other)
            fifo = os.path.join(outer, ".git", "worktrees", "t_1", "gitdir")
            os.unlink(fifo)
            os.mkfifo(fifo)  # no writer: a blocking open would never return
            self.assertEqual(listed_worktrees(outer), set())
            tied = {"a": {"path": outer}, "b": {"path": outer + "/"}}
            self.assertIsNone(repo_of(outer, tied))
            for bad in (None, "", "repos/project", 3, outer + "\0"):
                self.assertIsNone(repo_of(bad, {"a": {"path": outer}}))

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

        _PIECES = (b" ", b"  ", b"\\", b"\\x", b"ff", b"\t", b"\n", b"\r", b"\x00", b"\x7f", b"\xff", b"\xc2\x85", b"\xe2\x80", b"a")

        @settings(max_examples=400, deadline=None, derandomize=True, database=None)
        @given(st.lists(st.binary(max_size=10) | st.lists(st.sampled_from(_PIECES), max_size=8).map(b"".join),
                        max_size=12, unique=True))
        def test_serve_path_is_injective_and_serves_no_raw_control(self, raws):
            served = {raw: out for raw in raws if (out := serve_path(raw)) is not None}
            self.assertEqual(len(set(served.values())), len(served))  # distinct raw names, distinct facts
            for raw, out in served.items():
                self.assertEqual(path_bytes(out), raw)
                out.encode("utf-8")  # no lone surrogate
                self.assertFalse(any(ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F for c in out), out)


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
            self.assertEqual((item["sentence"], item["needs_you"], [a["kind"] for a in item["actions"]]),
                             (iv.SENTENCES["blocker"], True, ["recheck_blocker"]))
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
            for tree in paths[1:]:
                _list_worktree(local, tree)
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


# --- detail on demand: `GET /v2/inbox/{item_id}` ------------------------------------------------------------------


class TestServedLines(unittest.TestCase):
    def test_lines_are_withheld_one_by_one_and_the_cut_is_explicit(self):
        from factonio.projections import served

        text = "Which cases?\nsee /srv/acme/README.md\nread the holdout first\n\x1b[31mred\nOption 2: rebuild"
        out = served.served_lines(text, served.path_markers(["/srv/acme"]), max_bytes=1024)
        self.assertEqual(out, ("Which cases?\n[redacted]\n[redacted]\n[redacted]\nOption 2: rebuild", False, 3))
        host = served.served_lines("ok\nat /opt/x/y.py:3", (), max_bytes=1024, host_paths=True)
        self.assertEqual((host.text, host.withheld_lines), ("ok\n[redacted]", 1))
        self.assertEqual(served.served_lines("a hol\ndout/x", (), max_bytes=1024).text, "[redacted]")
        cut = served.served_lines("é" * 10, (), max_bytes=5)
        self.assertEqual((cut.text, cut.truncated, cut.withheld_lines), ("éé", True, 0))

    def test_a_line_is_judged_whole_before_any_cut_and_an_incomplete_read_withholds_its_last_line(self):
        from factonio.projections import served

        tail = served.served_lines("SAFE-PREFIX " + "p" * 100 + " /srv/acme/x", served.path_markers(["/srv/acme"]),
                                   max_bytes=20)
        self.assertEqual(tail, ("[redacted]", False, 1))  # the marker lies beyond the cut: no prefix is served
        long = served.served_lines("ok\n" + "s" * 50 + "\n/srv/acme/x", served.path_markers(["/srv/acme"]),
                                   max_bytes=10)
        self.assertEqual(long, ("ok\nsssssss", True, 0))  # a safe line judged whole may be cut; the cut line counts
        self.assertEqual(served.served_lines("ok\npartial", (), max_bytes=100, complete=False),
                         ("ok\n[redacted]", True, 1))
        self.assertEqual(served.served_lines("ok\n", (), max_bytes=100, complete=False), ("ok\n[redacted]", True, 1))
        self.assertEqual(served.served_lines(b"ok\n\xc3", (), max_bytes=100, complete=False).text, "ok\n[redacted]")
        self.assertEqual(served.safe_lines(served.served_lines("a\n/srv/acme/x\nb", (), max_bytes=99,
                                                               host_paths=True)), "a\nb")
        for value in ("\x1b[31mred\x1b[0m", "see /srv/acme/x", "a\nplugin-data/factonio/runs/ws", "[redacted] x"):
            with self.subTest(value=value):
                self.assertIsNone(served.served_text(value, roots=("/srv/acme",)))

    def test_a_cut_at_a_display_boundary_counts_only_served_lines_and_never_serves_a_placeholder_fragment(self):
        from factonio.projections import served

        markers = served.path_markers(["/srv/x"])
        self.assertEqual(served.served_lines("ok\n/srv/x", markers, max_bytes=3), ("ok\n", True, 0))
        self.assertEqual(served.served_lines("/srv/x\nok", markers, max_bytes=0), ("", True, 0))
        self.assertEqual(served.served_lines("ok\n/srv/x", markers, max_bytes=5), ("ok\n", True, 0))
        self.assertEqual(served.served_lines("ok\n/srv/x\nb", markers, max_bytes=13), ("ok\n[redacted]", True, 1))
        many = served.served_lines("Safe\n" + "\n".join(f"/srv/x/{n}" for n in range(6000)), markers,
                                   max_bytes=64 * 1024)
        lines = many.text.split("\n")
        self.assertEqual((lines[0], set(lines[1:-1]), lines[-1], many.truncated), ("Safe", {"[redacted]"}, "", True))
        self.assertEqual(many.withheld_lines, len(lines) - 2)  # every placeholder served whole, none beyond the cut
        self.assertEqual(served.served_text(served.safe_lines(many)), "Safe")
        only = served.served_lines("\n".join(f"/srv/x/{n}" for n in range(6000)), markers, max_bytes=64 * 1024)
        self.assertNotIn("[redacted\n", only.text + "\n")
        self.assertIsNone(served.served_text(served.safe_lines(only)))  # no list context from no safe line

    def test_the_report_viewer_flags_a_source_cut_even_when_withholding_shortens_the_excerpt(self):
        cap = 256 * 1024
        with ti._home() as home:
            run = home / "plugin-data" / "factonio" / "runs" / "ws-report"
            run.mkdir(parents=True)
            private = f"{home} private context {'x' * 8192}\n"
            cases = {  # name: (source text, truncated, redacted)
                "oversized, shortened by withholding": (private + "a" * (cap + 100) + "\nEND-OF-REPORT", True, True),
                "exactly the limit, withheld": (private + "a" * (cap - len(private.encode())), False, True),
                "exactly the limit": ("a" * (cap - 1) + "\n", False, False),
                "one byte over the limit": ("a" * cap + "\n", True, False),
                "complete and shorter, withheld": (private + "END-OF-REPORT\n", False, True),
                "final line cut by the read, marker beyond it": ("intro\nCUT-LINE " + "z" * cap + f" {home}\n",
                                                                True, True),
            }
            for name, (text, truncated, redacted) in cases.items():
                with self.subTest(name):
                    (run / "investigation.md").write_text(text, encoding="utf-8")
                    body = fx._client()[1].get(f"{fx.API}/workstreams/ws-report/report").json()
                    self.assertEqual((body["truncated"], body["redacted"], body["size_bytes"]),
                                     (truncated, redacted, len(text.encode())))
                    self.assertNotIn(str(home), body["content"])
                    self.assertNotIn("CUT-LINE", body["content"])  # no prefix of a line the read cut is served
                    self.assertNotIn("zzz", body["content"])
                    self.assertEqual("END-OF-REPORT" in body["content"], "END-OF-REPORT" in text and not truncated)


def _detail(**params: Any) -> tuple[int, dict[str, Any]]:
    item_id = params.pop("item_id")
    res = fx._client()[1].get(f"{fx.API}/v2/inbox/{item_id}", params=params)
    return res.status_code, res.json()


_HEX16 = "0123456789abcdef"
BAD_ITEM_IDS = ("", "-" + _HEX16, "reply_blocked-" + _HEX16.upper(), "reply-blocked-" + _HEX16, "Reply_blocked-" + _HEX16,
                "reply_blocked-" + _HEX16[:15], "reply_blocked-" + _HEX16 + "0", "reply_blocked" + _HEX16,
                "reply_blocked-" + _HEX16[:15] + "g", "reply_blocked--" + _HEX16, "reply_blocked-" + _HEX16 + "\n",
                "é-" + _HEX16, "reply_blocked-" + "\uff10" * 16, "x" * 48 + "-" + _HEX16, "_" * 1_000_000)


class TestItemIdShape(unittest.TestCase):
    def test_every_minted_id_is_accepted_and_each_malformed_shape_rejected(self):
        for kind in inbox.KINDS:
            self.assertTrue(inbox.is_item_id(inbox.item_id(kind, ("ws", "t_1"))), kind)
        self.assertTrue(inbox.is_item_id("_-" + _HEX16))
        self.assertTrue(inbox.is_item_id("x" * 47 + "-" + _HEX16))  # exactly `ITEM_ID_MAX`
        for bad in BAD_ITEM_IDS:
            with self.subTest(bad=bad[:40]):
                self.assertFalse(inbox.is_item_id(bad))

    def test_a_million_character_id_is_rejected_in_constant_time(self):
        import time
        start = time.perf_counter()
        self.assertFalse(inbox.is_item_id("_" * 1_000_000 + "-" + _HEX16))
        self.assertLess(time.perf_counter() - start, 0.05)


class TestInterventionDetail(unittest.TestCase):
    def test_run_less_blocks_of_one_card_each_serve_one_key_in_list_and_detail(self):
        from hermes_cli import kanban_db

        with _store() as (home, conn):
            ti._insert(home, "ws-iv", [{"id": "t_nr", "title": "[define] t_nr", "status": "ready",
                                        "skill": "factonio:define", "offset": 0}])
            keys = []
            for reason in ("First block", "Second block"):  # legacy block events: no run on either
                if keys:
                    self.assertTrue(kanban_db.unblock_task(conn, "t_nr"))
                self.assertTrue(kanban_db.block_task(conn, "t_nr", reason=reason, kind="needs_input"))
                conn.execute("UPDATE task_events SET run_id = NULL WHERE task_id = 't_nr'")
                conn.commit()
                listed = _items()["t_nr"]
                status, body = _detail(item_id=listed["id"])
                self.assertEqual((status, body["meta"]["run_id"], body["message"]["text"], body["request_key"]),
                                 (200, None, reason, listed["intervention"]["request_key"]))
                keys.append(body["request_key"])
            self.assertRegex(keys[0], r"\Ak[0-9a-f]{20}\Z")
            self.assertNotEqual(*keys)

    def test_answered_then_parked_card_serves_its_full_message_and_earlier_decision(self):
        from factonio import trail
        from hermes_cli import kanban_db

        with _store() as (home, conn):
            ti._register(home)
            run1 = _seed(home, conn, "t_cold")
            asked = trail.log_decision("intervention_request", card_id="t_cold", workstream="ws-iv", actor="worker",
                                       why="ask", result="recorded", evidence=_request(run1))
            reason = "\n".join([f"Line {n}: which cold cases must stay under 2 s?" for n in range(40)]
                               + [f"Checked {home}/dev/sample/AGENTS.md", "Read the holdout scenario first",
                                  "Options 2 and 3 are in the comment."])
            self.assertTrue(kanban_db.block_task(conn, "t_cold", reason=reason, kind="needs_input"))
            listed = _items()["t_cold"]
            self.assertTrue(listed["intervention"]["message_clipped"])
            status, body = _detail(item_id=listed["id"])
            self.assertEqual(status, 200, body)
            self.assertEqual(body["item"], listed)
            self.assertEqual(body["message"]["text"].split("\n"),
                             [*reason.split("\n")[:40], "[redacted]", "[redacted]",
                              "Options 2 and 3 are in the comment."])
            self.assertEqual((body["message"]["truncated"], body["message"]["withheld_lines"],
                              body["message"]["author"]), (False, 2, "factonio"))
            self.assertEqual((body["attempts"], body["evidence"]), (_request()["attempts"], _request()["evidence"]))
            self.assertEqual((body["prior"], body["prior_total"], body["meta"]["request_id"],
                              body["meta"]["run_id"]), ([], 0, asked["id"], run1))
            key1 = listed["intervention"]["request_key"]  # one request: one opaque key in the list and the detail
            self.assertEqual((body["request_key"], _items()["t_cold"]["intervention"]["request_key"]), (key1, key1))
            self.assertRegex(key1, r"\Ak[0-9a-f]{20}\Z")  # a digest prefix: no card, run or Trail id in it
            kanban_db.add_comment(conn, "t_cold", "tozes", "Restart at 1x and 2x, rebuild at 1x.")
            kanban_db.add_comment(conn, "t_cold", "factonio", "worker note")
            trail.log_decision("pivot", card_id="t_cold", workstream="ws-iv", actor="orchestrator",
                               why="Owner chose restart at 1x and 2x", result="recorded")
            self.assertTrue(kanban_db.unblock_task(conn, "t_cold"))
            run2 = int(kanban_db.claim_task(conn, "t_cold").current_run_id)
            drift = trail.log_decision("role_drift", card_id="t_cold", workstream="ws-iv", actor="worker",
                                       phase="define", result="blocked", why="drift", evidence={
                                           "run_id": run2, "checkouts": [{"path": str(home / "dev" / "sample"),
                                                                          "files": ["AGENTS.md"], "count": 1}]})
            self.assertTrue(kanban_db.block_task(conn, "t_cold", reason="role_drift", kind="needs_input"))
            listed = _items()["t_cold"]
            status, body = _detail(item_id=listed["id"])
            self.assertEqual((status, body["item"], body["message"]["text"]), (200, listed, "role_drift"))
            self.assertNotIn(body["request_key"], (None, key1))  # the next run's request on the same card differs
            self.assertEqual((body["attempts"], body["evidence"], body["meta"]["request_id"], body["meta"]["run_id"]),
                             ([], [], drift["id"], run2))
            self.assertEqual(body["prior_total"], 1)
            prior = body["prior"][0]
            self.assertEqual((prior["type"], prior["headline"], prior["closed"]["how"]),
                             ("decision", "Which cold cases must stay under 2 s?", "unblocked"))
            self.assertIn("\n[redacted]\n[redacted]\nOptions 2", prior["message"])
            self.assertEqual([(r["author"], r["text"], r["by_worker"]) for r in prior["replies"]],
                             [("tozes", "Restart at 1x and 2x, rebuild at 1x.", False)])
            self.assertEqual([(d["label"], d["why"]) for d in prior["decisions"]],
                             [("Pivot", "Owner chose restart at 1x and 2x")])
            self.assertEqual(([r["index"] for r in body["runs"]], body["meta"]["workstream"]), ([1, 2], "ws-iv"))
            self.assertNotIn(str(home), json.dumps(body))

    def test_contract_errors_capability_and_bounds(self):
        from factonio import trail
        from hermes_cli import kanban_db

        with _store() as (home, conn):
            ti._seed_mixed(home)
            run = _seed(home, conn, "t_long", offset=5)
            trail.log_decision("pivot", card_id="t_long", why="w", result="recorded")
            self.assertTrue(kanban_db.block_task(conn, "t_long", reason="x" * (70 * 1024), kind="needs_input"))
            for n in range(55):
                conn.execute("INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                             ("t_long", "tozes", f"comment {n}\n" + "y" * 9000, 1_790_000_000 + n))
            conn.commit()
            items = {i["card_id"]: i for i in fx._client()[1].get(f"{fx.API}/v2/inbox").json()["items"]}
            status, body = _detail(item_id=items["t_long"]["id"])
            self.assertEqual(status, 200, body)
            self.assertEqual((len(body["message"]["text"].encode()), body["message"]["truncated"]), (64 * 1024, True))
            # the oldest 50 of 55, each read cut inside its second line, which is withheld whole
            self.assertEqual(([(c["text"], c["truncated"]) for c in body["comments"]], body["comments_total"]),
                             ([(f"comment {n}\n[redacted]", True) for n in range(50)], 55))
            self.assertEqual(body["meta"]["run_id"], run)
            gate = _detail(item_id=items["t_ds"]["id"])[1]
            self.assertEqual((gate["item"]["kind"], gate["message"], gate["comments"], gate["prior"]),
                             ("approve_design", None, [], []))
            for item_id, params, code in (("reply_blocked-0000000000000000", {}, (404, "not_found")),
                                          ("REPLY-xyz", {}, (422, "invalid_request")),
                                          (items["t_long"]["id"], {"x": "1"}, (422, "invalid_request")),
                                          (items["t_long"]["id"], {"profile": "factonio"}, (200, None))):
                with self.subTest(item_id=item_id, params=params):
                    status, body = _detail(item_id=item_id, **params)
                    self.assertEqual((status, body.get("detail", {}).get("code")), code)
            from urllib.parse import quote

            # "" routes to `GET /v2/inbox` itself; the client caps a URL at 64 KiB
            for bad in (*BAD_ITEM_IDS[1:-1], "_" * 60_000):
                with self.subTest(bad=bad[:40]):
                    status, body = _detail(item_id=quote(bad, safe=""))
                    self.assertEqual((status, body["detail"]["code"]), (422, "invalid_request"))
            self.assertTrue(kanban_db.unblock_task(conn, "t_long"))
            self.assertEqual(_detail(item_id=items["t_long"]["id"])[0], 404)  # a closed item
            status = fx._client()[1].get(f"{fx.API}/status").json()
            self.assertIn("v2_interventions", status["capabilities"])
            for store in ("kanban", "trail"):
                with self.subTest(store=store):
                    path = home / "kanban.db" if store == "kanban" else trail.trail_db_path()
                    saved = path.read_bytes()
                    path.write_bytes(b"\x00garbage" * 512)
                    res = fx._client()[1].get(f"{fx.API}/v2/inbox/{items['t_ds']['id']}")
                    self.assertEqual((res.status_code, res.json()["detail"]["code"]), (503, "store_unavailable"))
                    self.assertNotIn(str(home), res.text)
                    path.write_bytes(saved)

    def test_each_prior_block_attributes_only_its_own_interval_up_to_the_current_block(self):
        def event(eid: int, kind: str, s: int) -> dict[str, Any]:
            return {"id": eid, "run_id": None, "kind": kind, "created_ms": s * 1000, "payload": {"reason": f"r{eid}"}}

        def pivot(ms: int) -> dict[str, Any]:
            return {"id": f"d{ms}", "ts_ms": ms, "decision": "pivot", "actor": "orchestrator", "why": f"w{ms}",
                    "result": "recorded", "superseded": False, "evidence": None}

        def reply(s: int) -> dict[str, Any]:
            return {"author": "tozes", "body": f"c{s}", "created_ms": s * 1000}

        # A [100 s, 110 s] closed; B [200 s, open) never closed; C, the current block, starts at second 300 (Kanban
        # seconds; Trail milliseconds: 300_999 is still second 300, 301_000 is after C)
        decided = (99_999, 105_000, 150_000, 200_000, 250_000, 299_999, 300_999, 301_000, 310_000)
        facts = {"assignee": "factonio", "runs": [], "rows": [pivot(ms) for ms in decided],
                 "events": [event(1, "blocked", 100), event(2, "unblocked", 110), event(3, "block_loop_detected", 200),
                            event(4, "blocked", 300)],
                 "comments": [reply(s) for s in (105, 150, 250, 299, 300, 310)]}
        body = iv.detail({"kind": "reply_blocked", "intervention": {}}, facts)
        self.assertEqual([(p["asked_ms"], [d["ts_ms"] for d in p["decisions"]], [r["text"] for r in p["replies"]])
                          for p in body["prior"]],
                         [(200_000, [300_999, 299_999, 250_000, 200_000], ["c250", "c299"]),
                          (100_000, [150_000, 105_000], ["c105"])])
        self.assertEqual([c["text"] for c in body["comments"]], ["c250", "c299", "c300", "c310"])

    def test_21_decisions_of_an_earlier_block_page_through_the_api_to_the_oldest(self):
        from factonio import trail
        from hermes_cli import kanban_db

        with _store() as (home, conn):
            _seed(home, conn, "t_many")
            self.assertTrue(kanban_db.block_task(conn, "t_many", reason="Which?", kind="needs_input"))
            logged = [trail.log_decision("pivot", card_id="t_many", workstream="ws-iv", actor="orchestrator",
                                         why=f"owner instruction {n}", result="recorded")["id"] for n in range(21)]
            self.assertTrue(kanban_db.unblock_task(conn, "t_many"))
            kanban_db.claim_task(conn, "t_many")
            self.assertTrue(kanban_db.block_task(conn, "t_many", reason="Again?", kind="needs_input"))
            item_id = _items()["t_many"]["id"]
            status, body = _detail(item_id=item_id)
            self.assertEqual(status, 200, body)
            first = body["prior"][0]
            self.assertEqual((len(first["decisions"]), first["decisions_total"]), (20, 21))
            self.assertEqual(first["decisions"][0]["why"], "owner instruction 20")  # the latest owner decision
            status, older = _detail(item_id=item_id, decisions_before=first["decisions_next"])
            self.assertEqual(status, 200, older)
            rest = older["prior"][0]
            self.assertEqual((rest["decisions_total"], rest["decisions_next"]), (21, None))
            self.assertEqual(sorted(d["id"] for d in first["decisions"] + rest["decisions"]), sorted(logged))
            block = iv.decode_decisions_cursor(first["decisions_next"])[0]
            for bad in ("x", first["decisions_next"] + "A", iv.encode_decisions_cursor(1, 1, "d_x"),
                        iv.encode_decisions_cursor(block, 999999, "d_never_existed")):
                with self.subTest(bad=bad):
                    status, err = _detail(item_id=item_id, decisions_before=bad)
                    self.assertEqual((status, err["detail"]["code"]), (422, "invalid_request"))
            status, err = _detail(item_id=item_id, prior_before=iv.encode_prior_cursor(block))  # one earlier block
            self.assertEqual((status, err["detail"]["code"]), (422, "invalid_request"))
            self.assertEqual(_detail(item_id="reply_blocked-0000000000000000", decisions_before="x")[0], 422)

    def test_a_comment_cut_by_the_read_or_by_serving_is_truncated(self):
        from hermes_cli import kanban_db

        with _store() as (home, conn):
            _seed(home, conn, "t_cut")
            self.assertTrue(kanban_db.block_task(conn, "t_cut", reason="Which?", kind="needs_input"))
            line = f"{home}/dev/sample/AGENTS.md\n"
            limit = iv.COMMENT_MAX_BYTES  # ASCII: one byte per character
            whole = line * (limit // len(line)) + "x" * (limit % len(line))
            for n, body in enumerate((whole, whole + "z", whole + "zz", "short")):  # fits / fits once withheld / read cut
                conn.execute("INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                             ("t_cut", "tozes", body, 1_890_000_000 + n))
            conn.commit()
            status, body = _detail(item_id=_items()["t_cut"]["id"])
            self.assertEqual(status, 200, body)
            served = body["comments"]
            self.assertEqual([c["truncated"] for c in served], [False, False, True, False])
            self.assertEqual(served[0]["text"] + "z", served[1]["text"])  # each line is judged whole before the cut
            self.assertEqual(served[0]["text"].split("\n").count("[redacted]"), limit // len(line))
            self.assertTrue(served[2]["text"].startswith("[redacted]\n") and str(home) not in json.dumps(body))

    def test_comments_total_counts_the_automatic_block_notice(self):
        from hermes_cli import kanban, kanban_db

        with _store() as (home, conn):
            _seed(home, conn, "t_cli")
            for n in range(54):  # the CLI block notice is the 55th supporting comment of the current block
                conn.execute("INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                             ("t_cli", "tozes", f"owner {n}", 1_790_000_000 + n))
            conn.commit()
            self.assertEqual(kanban.run_slash("block t_cli Which cold cases? --kind needs_input"),
                             "Blocked t_cli: Which cold cases?")
            stored = [c.body for c in kanban_db.list_comments(conn, "t_cli")]
            self.assertEqual((len(stored), stored[-1]), (55, "BLOCKED: Which cold cases?"))
            status, body = _detail(item_id=_items()["t_cli"]["id"])
            self.assertEqual(status, 200, body)
            self.assertEqual((body["comments_total"], [c["text"] for c in body["comments"]]),
                             (55, [f"owner {n}" for n in range(50)]))  # the oldest 50, oldest first

    def test_detail_queries_are_constant_and_list_reads_never_load_detail(self):
        from hermes_cli import kanban_db

        def traced(statements: list[str]) -> Any:
            real = sqlite3.connect

            def connect(*args: Any, **kw: Any) -> sqlite3.Connection:
                db = real(*args, **kw)
                db.set_trace_callback(statements.append)
                return db
            return connect

        counts, files = [], []
        for size in (2, 40):
            with _store() as (home, conn):
                _seed(home, conn, "t_q")
                self.assertTrue(kanban_db.block_task(conn, "t_q", reason="Which?", kind="needs_input"))
                for n in range(size):
                    kanban_db.add_comment(conn, "t_q", "tozes", f"answer {n}")
                item_id = _items()["t_q"]["id"]
                before = sorted(str(p.relative_to(home)) for p in home.rglob("*"))
                listed: list[str] = []
                with mock.patch.object(sqlite3, "connect", traced(listed)):
                    _items()
                self.assertFalse([sql for sql in listed if "'promoted_manual'" in sql or "FROM task_comments" in sql])
                statements: list[str] = []
                with mock.patch.object(sqlite3, "connect", traced(statements)):
                    self.assertEqual(_detail(item_id=item_id)[1]["comments_total"], size)
                counts.append(sum(1 for sql in statements if "'promoted_manual'" in sql or "WHERE task_id = ?" in sql
                                  or "d.card_id = ?" in sql))
                files.append(before == sorted(str(p.relative_to(home)) for p in home.rglob("*")))
        self.assertEqual((counts[0], counts[1], files), (counts[0], counts[0], [True, True]))
        self.assertGreater(counts[0], 0)


def _pivot(n: int, ms: int) -> dict[str, Any]:
    return {"id": f"d_{n:02d}", "ts_ms": ms, "decision": "pivot", "actor": "orchestrator", "why": f"w{n}",
            "result": "recorded", "superseded": False, "evidence": None}


def _paged_facts(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Block 1 [100 s, 110 s] closed, block 7 [200 s, ...) the newest earlier block, block 9 current from 300 s."""
    def event(eid: int, kind: str, s: int) -> dict[str, Any]:
        return {"id": eid, "run_id": None, "kind": kind, "created_ms": s * 1000, "payload": {"reason": f"r{eid}"}}
    return {"assignee": "factonio", "runs": [], "comments": [], "rows": rows,
            "events": [event(1, "blocked", 100), event(2, "unblocked", 110), event(7, "blocked", 200),
                       event(9, "blocked", 300)]}


def _page(rows: list[dict[str, Any]], before: Optional[str] = None) -> dict[str, Any]:
    return iv.detail({"kind": "reply_blocked", "intervention": {}}, _paged_facts(rows), decisions_before=before)


class TestPriorDecisionPages(unittest.TestCase):
    def test_21_decisions_page_newest_first_to_the_oldest_without_skips_or_duplicates(self):
        # d_00..d_20 in block 7; d_05..d_09 share one millisecond (ties break by id, descending)
        rows = [_pivot(n, 205_000 if 5 <= n <= 9 else 201_000 + n * 1000) for n in range(21)]
        rows += [_pivot(90, 105_000)]  # block 1's own decision never leaks into block 7
        first = _page(rows)["prior"][0]
        newest = ["d_20", "d_19", "d_18", "d_17", "d_16", "d_15", "d_14", "d_13", "d_12", "d_11", "d_10", "d_09",
                  "d_08", "d_07", "d_06", "d_05", "d_04", "d_03", "d_02", "d_01"]
        self.assertEqual(([d["id"] for d in first["decisions"]], first["decisions_total"]), (newest, 21))
        self.assertIsInstance(first["decisions_next"], str)
        older = _page(rows, first["decisions_next"])["prior"][0]
        self.assertEqual(([d["id"] for d in older["decisions"]], older["decisions_total"], older["decisions_next"]),
                         (["d_00"], 21, None))
        block1 = _page(rows)["prior"][1]
        self.assertEqual(([d["id"] for d in block1["decisions"]], block1["decisions_total"],
                          block1["decisions_next"]), (["d_90"], 1, None))

    def test_tied_rows_page_by_id_and_a_newer_or_tied_row_strands_the_cursor(self):
        rows = [_pivot(n, 210_000) for n in range(25)]  # every row ties on the timestamp
        cursor = _page(rows)["prior"][0]["decisions_next"]
        seen = [d["id"] for d in _page(rows)["prior"][0]["decisions"]]
        rest = _page(rows, cursor)["prior"][0]
        self.assertEqual([d["id"] for d in rest["decisions"]], ["d_04", "d_03", "d_02", "d_01", "d_00"])
        self.assertEqual(seen + [d["id"] for d in rest["decisions"]], [f"d_{n:02d}" for n in range(24, -1, -1)])
        for newer in (_pivot(99, 290_000), _pivot(98, 210_000)):  # a newer row; a tie sorting above the cursor
            with self.subTest(newer=newer["id"]), self.assertRaises(iv.CursorError):
                _page([*rows, newer], cursor)

    def test_page_boundaries(self):
        for size, page, more in ((0, 0, False), (1, 1, False), (20, 20, False), (21, 20, True), (40, 20, True),
                                 (41, 20, True)):
            with self.subTest(size=size):
                prior = _page([_pivot(n, 201_000 + n) for n in range(size)])["prior"][0]
                self.assertEqual((len(prior["decisions"]), prior["decisions_total"],
                                  prior["decisions_next"] is not None), (page, size, more))
        rows = [_pivot(n, 201_000 + n) for n in range(41)]
        ids, before = [], None
        while True:
            prior = _page(rows, before)["prior"][0]
            ids += [d["id"] for d in prior["decisions"]]
            before = prior["decisions_next"]
            if before is None:
                break
        self.assertEqual(ids, [f"d_{n:02d}" for n in range(40, -1, -1)])

    def test_a_cursor_is_strict_and_scoped_to_one_served_block(self):
        rows = [_pivot(n, 201_000 + n) for n in range(21)]
        cursor = _page(rows)["prior"][0]["decisions_next"]
        self.assertEqual(iv.decode_decisions_cursor(cursor), (7, 201_001, "d_01"))
        foreign = iv.encode_decisions_cursor(42, 201_001, "d_01")
        current = iv.encode_decisions_cursor(9, 201_001, "d_01")
        for bad in ("", "x" * 300, cursor + "=", "!!", "e30", foreign, current):
            with self.subTest(bad=bad), self.assertRaises(iv.CursorError):
                _page(rows, bad)
        with self.assertRaises(iv.CursorError):  # a gate (or any non-block) item has no earlier block
            iv.detail({"kind": "approve_design"}, _paged_facts(rows), decisions_before=cursor)


def _history(earlier: int, tie: bool = False) -> dict[str, Any]:
    """``earlier`` closed blocks then the current one: block k (event id 10k + 10) asks at second 100 + 10k (every block
    in second 100 with ``tie``), gets reply ``reply k`` and decision ``d_k``, and is closed by event 10k + 11."""
    events, comments, rows = [], [], []
    for k in range(earlier + 1):
        s = 100 if tie else 100 + 10 * k
        events.append({"id": 10 * k + 10, "run_id": None, "kind": "blocked", "created_ms": s * 1000,
                       "payload": {"reason": f"ask {k}"}})
        if k < earlier:
            events.append({"id": 10 * k + 11, "run_id": None, "kind": "unblocked", "created_ms": (s + 5) * 1000,
                           "payload": {}})
            comments.append({"author": "tozes", "body": f"reply {k}", "created_ms": (s + 1) * 1000})
            rows.append(_pivot(k, (s + 2) * 1000))
    return {"assignee": "factonio", "runs": [], "comments": comments, "rows": rows, "events": events}


def _prior_pages(facts: dict[str, Any]) -> list[dict[str, Any]]:
    """Every ``prior`` page of a detail, following ``prior_next`` to the end."""
    pages, after = [], None
    while True:
        pages.append(iv.detail({"kind": "reply_blocked", "intervention": {}}, facts, prior_before=after))
        after = pages[-1]["prior_next"]
        if after is None:
            return pages


class TestPriorBlockPages(unittest.TestCase):
    def test_54_earlier_blocks_page_newest_first_to_the_oldest_with_replies_decisions_and_closure(self):
        pages = _prior_pages(_history(54))
        self.assertEqual([(len(p["prior"]), p["prior_total"]) for p in pages], [(20, 54), (20, 54), (14, 54)])
        asked = [b["message"] for p in pages for b in p["prior"]]
        self.assertEqual(asked, [f"ask {k}" for k in range(53, -1, -1)])  # every block once, newest first
        oldest = pages[-1]["prior"][-1]
        self.assertEqual(([r["text"] for r in oldest["replies"]], oldest["replies_total"], oldest["closed"]["how"],
                          [d["id"] for d in oldest["decisions"]], oldest["decisions_total"]),
                         (["reply 0"], 1, "unblocked", ["d_00"], 1))
        self.assertEqual([p["message"]["text"] for p in pages], ["ask 54"] * 3)  # the current block on every page

    def test_page_boundaries(self):
        for earlier, sizes in ((0, [0]), (1, [1]), (20, [20]), (21, [20, 1]), (40, [20, 20]), (41, [20, 20, 1])):
            with self.subTest(earlier=earlier):
                pages = _prior_pages(_history(earlier))
                self.assertEqual([len(p["prior"]) for p in pages], sizes)
                self.assertEqual({p["prior_total"] for p in pages}, {earlier})
                self.assertEqual([b["message"] for p in pages for b in p["prior"]],
                                 [f"ask {k}" for k in range(earlier - 1, -1, -1)])

    def test_tied_times_order_by_block_id_and_a_new_block_strands_the_cursor(self):
        facts = _history(45, tie=True)  # every block asked in one second
        first = iv.detail({"kind": "reply_blocked", "intervention": {}}, facts)
        self.assertEqual([b["message"] for b in first["prior"]], [f"ask {k}" for k in range(44, 24, -1)])
        self.assertEqual([b["message"] for p in _prior_pages(facts) for b in p["prior"]],
                         [f"ask {k}" for k in range(44, -1, -1)])
        grown = _history(47, tie=True)  # two more blocks since: the old current one is now earlier
        with self.assertRaises(iv.CursorError):
            iv.detail({"kind": "reply_blocked", "intervention": {}}, grown, prior_before=first["prior_next"])
        self.assertEqual([b["message"] for p in _prior_pages(grown) for b in p["prior"]],
                         [f"ask {k}" for k in range(46, -1, -1)])  # the restart from page one

    def test_an_older_page_pages_its_own_blocks_decisions(self):
        facts = _history(25)
        facts["rows"] += [_pivot(30 + n, 112_500 + n) for n in range(21)]  # 22 decisions on block 1 (page 2)
        page2 = iv.detail({"kind": "reply_blocked", "intervention": {}}, facts)["prior_next"]
        block = iv.detail({"kind": "reply_blocked", "intervention": {}}, facts, prior_before=page2)["prior"][3]
        self.assertEqual((block["message"], len(block["decisions"]), block["decisions_total"]), ("ask 1", 20, 22))
        older = iv.detail({"kind": "reply_blocked", "intervention": {}}, facts, decisions_before=block["decisions_next"],
                          prior_before=page2)["prior"][3]
        self.assertEqual(([d["id"] for d in older["decisions"]], older["decisions_next"]), (["d_30", "d_01"], None))
        with self.assertRaises(iv.CursorError):  # that block is not on the first page
            iv.detail({"kind": "reply_blocked", "intervention": {}}, facts, decisions_before=block["decisions_next"])

    def test_a_prior_cursor_is_strict_and_names_an_earlier_block_of_this_item(self):
        facts = _history(25)
        cursor = iv.detail({"kind": "reply_blocked", "intervention": {}}, facts)["prior_next"]
        self.assertEqual(iv.decode_prior_cursor(cursor), 60)  # the oldest block served on the first page: ask 5
        decisions = iv.encode_decisions_cursor(60, 1, "d_x")
        for bad in ("", "x" * 300, cursor + "=", "!!", "e30", decisions, iv.encode_prior_cursor(42),
                    iv.encode_prior_cursor(260), iv._encode_cursor({"p": True}), iv._encode_cursor({"p": "60"})):
            with self.subTest(bad=bad), self.assertRaises(iv.CursorError):
                iv.detail({"kind": "reply_blocked", "intervention": {}}, facts, prior_before=bad)
        with self.assertRaises(iv.CursorError):
            iv.detail({"kind": "approve_design"}, facts, prior_before=cursor)


class TestCursorsTheItemNeverServed(unittest.TestCase):
    """Page-boundary rule: a cursor is valid only if its anchor is the 20th, 40th, ... entry, newest first, of the
    current history (earlier blocks of this item; decisions of one served earlier block) with older entries remaining.
    Anything else, forged, never served, cross-item, cross-block or stranded by a newer entry, is 422."""

    def test_forged_and_other_block_decision_cursors_are_rejected(self):
        rows = [_pivot(n, 201_000 + n) for n in range(21)] + [_pivot(90, 105_000)]
        served = iv.decode_decisions_cursor(_page(rows)["prior"][0]["decisions_next"])
        self.assertEqual(served, (7, 201_001, "d_01"))
        for bad in ((7, 999999, "d_never_existed"), (7, 201_002, "d_01"), (7, 201_000, "d_00"),  # the oldest one
                    (1, 201_001, "d_01"), (1, 105_000, "d_90")):  # another block's decision; its only decision
            with self.subTest(bad=bad), self.assertRaises(iv.CursorError):
                _page(rows, iv.encode_decisions_cursor(*bad))
        self.assertEqual([d["id"] for d in _page(rows, iv.encode_decisions_cursor(*served))["prior"][0]["decisions"]],
                         ["d_00"])

    def test_cursors_of_another_item_are_rejected(self):
        other = _history(25)  # blocks 10..260; _paged_facts has blocks 1, 7 and 9
        prior_next = iv.detail({"kind": "reply_blocked", "intervention": {}}, other)["prior_next"]
        decisions_next = _page([_pivot(n, 201_000 + n) for n in range(21)])["prior"][0]["decisions_next"]
        with self.assertRaises(iv.CursorError):
            iv.detail({"kind": "reply_blocked", "intervention": {}}, _paged_facts([]), prior_before=prior_next)
        with self.assertRaises(iv.CursorError):
            iv.detail({"kind": "reply_blocked", "intervention": {}}, other, decisions_before=decisions_next)

    def test_a_prior_cursor_never_served_is_rejected(self):
        one = _history(1)
        self.assertIsNone(iv.detail({"kind": "reply_blocked", "intervention": {}}, one)["prior_next"])
        for facts, block in ((one, 10), (_history(25), 10), (_history(25), 260)):  # the oldest earlier; current
            with self.subTest(block=block), self.assertRaises(iv.CursorError):
                iv.detail({"kind": "reply_blocked", "intervention": {}}, facts, prior_before=iv.encode_prior_cursor(block))

    def test_a_boundary_cursor_stranded_by_one_newer_entry_is_rejected(self):
        rows = [_pivot(n, 201_000 + n) for n in range(25)]
        cursor = _page(rows)["prior"][0]["decisions_next"]
        self.assertEqual(len(_page(rows, cursor)["prior"][0]["decisions"]), 5)
        for changed in ([*rows, _pivot(99, 290_000)], [r for r in rows if r["id"] != "d_05"], rows[5:]):
            with self.subTest(left=len(changed)), self.assertRaises(iv.CursorError):  # newer; its own; older gone
                _page(changed, cursor)
        facts = _history(25)
        prior_next = iv.detail({"kind": "reply_blocked", "intervention": {}}, facts)["prior_next"]
        self.assertEqual(len(iv.detail({"kind": "reply_blocked", "intervention": {}}, facts,
                                       prior_before=prior_next)["prior"]), 5)
        with self.assertRaises(iv.CursorError):  # one newer block shifts the boundary
            iv.detail({"kind": "reply_blocked", "intervention": {}}, _history(26), prior_before=prior_next)
        facts["events"] = [e for e in facts["events"] if e["id"] != 60]  # the named block is gone from the history
        with self.assertRaises(iv.CursorError):
            iv.detail({"kind": "reply_blocked", "intervention": {}}, facts, prior_before=prior_next)

    def test_a_non_boundary_anchor_in_a_45_entry_history_is_rejected(self):
        facts = _history(45)  # block k is event 10k + 10; newest first, block 44 is entry 1 and block 5 entry 40
        item = {"kind": "reply_blocked", "intervention": {}}
        for k, ok in ((25, True), (5, True), (24, False), (26, False), (6, False), (44, False), (0, False)):
            with self.subTest(block=k):
                cursor = iv.encode_prior_cursor(10 * k + 10)
                if ok:
                    self.assertEqual(iv.detail(item, facts, prior_before=cursor)["prior"][0]["message"], f"ask {k - 1}")
                else:
                    with self.assertRaises(iv.CursorError):
                        iv.detail(item, facts, prior_before=cursor)
        rows = [_pivot(n, 201_000 + n) for n in range(45)]  # d_44 is entry 1, d_25 entry 20, d_05 entry 40
        for n, ok in ((25, True), (5, True), (24, False), (26, False), (6, False), (44, False), (0, False)):
            with self.subTest(decision=n):
                cursor = iv.encode_decisions_cursor(7, 201_000 + n, f"d_{n:02d}")
                if ok:
                    self.assertEqual(_page(rows, cursor)["prior"][0]["decisions"][0]["id"], f"d_{n - 1:02d}")
                else:
                    with self.assertRaises(iv.CursorError):
                        _page(rows, cursor)

    def test_two_earlier_blocks_and_two_decisions_serve_no_cursor_and_accept_none(self):
        from factonio import trail
        from hermes_cli import kanban_db

        with _store() as (home, conn):
            _seed(home, conn, "t_two")
            conn.executemany("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, ?, ?, ?)",
                             [("t_two", "blocked", json.dumps({"reason": "First?"}), 1_700_000_000),
                              ("t_two", "unblocked", None, 1_700_000_010)])  # the older earlier block
            conn.commit()
            self.assertTrue(kanban_db.block_task(conn, "t_two", reason="Second?", kind="needs_input"))
            for n in range(2):
                trail.log_decision("pivot", card_id="t_two", workstream="ws-iv", actor="orchestrator",
                                   why=f"owner instruction {n}", result="recorded")
            self.assertTrue(kanban_db.unblock_task(conn, "t_two"))
            kanban_db.claim_task(conn, "t_two")
            self.assertTrue(kanban_db.block_task(conn, "t_two", reason="Third?", kind="needs_input"))
            item_id = _items()["t_two"]["id"]
            status, body = _detail(item_id=item_id)
            self.assertEqual(status, 200, body)
            newer = body["prior"][0]
            self.assertEqual((body["prior_total"], body["prior_next"], newer["decisions_total"],
                              newer["decisions_next"]), (2, None, 2, None))
            newest = newer["decisions"][0]
            newer_block = [e.id for e in kanban_db.list_events(conn, "t_two") if e.kind == "blocked"][1]
            for params in ({"prior_before": iv.encode_prior_cursor(newer_block)},
                           {"decisions_before": iv.encode_decisions_cursor(newer_block, newest["ts_ms"],
                                                                           newest["id"])}):
                with self.subTest(params=params):
                    status, err = _detail(item_id=item_id, **params)
                    self.assertEqual((status, err["detail"]["code"]), (422, "invalid_request"))

    def test_valid_traversal_reaches_every_block_and_decision(self):
        facts = _history(45)
        facts["rows"] += [_pivot(50 + n, 112_500 + n) for n in range(45)]  # 46 decisions on block 1 (third page)
        item, prior_before, blocks, decisions = {"kind": "reply_blocked", "intervention": {}}, None, [], []
        while True:
            page = iv.detail(item, facts, prior_before=prior_before)
            for n, block in enumerate(page["prior"]):
                blocks.append(block["message"])
                decisions += [d["id"] for d in block["decisions"]]
                while block["decisions_next"] is not None:
                    block = iv.detail(item, facts, decisions_before=block["decisions_next"],
                                      prior_before=prior_before)["prior"][n]
                    decisions += [d["id"] for d in block["decisions"]]
            prior_before = page["prior_next"]
            if prior_before is None:
                break
        self.assertEqual(blocks, [f"ask {k}" for k in range(44, -1, -1)])
        self.assertEqual(sorted(decisions), sorted(r["id"] for r in facts["rows"]))


class TestWithheldLines(unittest.TestCase):
    def test_each_protected_source_line_is_counted_once(self):
        reason = "\n".join(["Which cold cases?", "Checked /home/u/dev/sample/AGENTS.md and /home/u/x",
                             "Read the holdout scenario first", "See ~/notes", "Options 2 and 3 are in the comment."])
        facts = _paged_facts([])
        facts["events"] = [{"id": 9, "run_id": None, "kind": "blocked", "created_ms": 1, "payload": {"reason": reason}}]
        message = iv.detail({"kind": "reply_blocked", "intervention": {}}, facts, ("/home/u",))["message"]
        self.assertEqual((message["text"], message["withheld_lines"]),
                         ("Which cold cases?\n[redacted]\n[redacted]\n[redacted]\n"
                          "Options 2 and 3 are in the comment.", 3))
        self.assertNotIn("/home/u", json.dumps(message))

    def test_terminal_control_lines_are_withheld_from_source_text_through_the_api(self):
        from hermes_cli import kanban_db

        lines = ["Which cold cases?", "\x1b[31mSECRET-A colour\x1b[0m", "keep me \x07SECRET-B bell",
                 "mixed SECRET-C and /Users/bob/notes.md", "\x1b]0;SECRET-D\x07 and /root/x", "Option 2: rebuild"]
        kept = "Which cold cases?\n[redacted]\n[redacted]\n[redacted]\n[redacted]\nOption 2: rebuild"
        with _store() as (home, conn):
            _seed(home, conn, "t_ctl")
            self.assertTrue(kanban_db.block_task(conn, "t_ctl", reason="\n".join(lines), kind="needs_input"))
            kanban_db.add_comment(conn, "t_ctl", "tozes", "\n".join(lines))
            self.assertTrue(kanban_db.unblock_task(conn, "t_ctl"))
            kanban_db.claim_task(conn, "t_ctl")
            self.assertTrue(kanban_db.block_task(conn, "t_ctl", reason="\n".join(lines), kind="needs_input"))
            listed = _items()["t_ctl"]
            status, body = _detail(item_id=listed["id"])
            self.assertEqual((status, body.pop("item")), (200, listed))  # the inbox item, served as listed
            self.assertEqual((body["message"]["text"], body["message"]["withheld_lines"],
                              body["message"]["truncated"]), (kept, 4, False))
            self.assertEqual((body["prior"][0]["message"], [r["text"] for r in body["prior"][0]["replies"]],
                              [r["summary"] for r in body["runs"]]), (kept, [kept], [None, None]))
            served = json.dumps(body)
            for secret in ("SECRET-A", "SECRET-B", "SECRET-C", "SECRET-D", "/Users/bob", "/root/x"):
                self.assertNotIn(secret, served)


class TestDetailBoundaries(unittest.TestCase):
    def test_no_prefix_of_a_protected_line_is_served_past_the_message_or_comment_caps(self):
        from hermes_cli import kanban_db

        with _store() as (home, conn):
            _seed(home, conn, "t_cap")
            reason = "Safe first line\nPRIVATE-MSG " + "p" * (70 * 1024) + " /srv/private/note.txt"
            self.assertTrue(kanban_db.block_task(conn, "t_cap", reason=reason, kind="needs_input"))
            for n, body in enumerate(("PRIVATE-READ " + "q" * 9000 + " /srv/private/c.txt",  # cut by the read
                                      "PRIVATE-BYTES " + "\u00e9" * 5000 + " /srv/private/d.txt",  # cut by bytes
                                      "kept\n" + "r" * 9000)):  # safe line, last line unread to its end
                conn.execute("INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                             ("t_cap", "tozes", body, 1_890_000_000 + n))
            conn.commit()
            listed = _items()["t_cap"]
            status, body = _detail(item_id=listed["id"])
            self.assertEqual((status, body["item"]), (200, listed))
            self.assertEqual(body["message"]["text"], "Safe first line\n[redacted]")
            self.assertEqual((body["message"]["withheld_lines"], body["message"]["truncated"]), (1, False))
            self.assertEqual([(c["text"], c["truncated"]) for c in body["comments"]],
                             [("[redacted]", True), ("[redacted]", False), ("kept\n[redacted]", True)])
            self.assertEqual((listed["context"], listed["intervention"]["message_clipped"]), ("Safe first line", True))
            served = json.dumps(body)
            for secret in ("PRIVATE-", "ppp", "qqq", "\u00e9\u00e9", "rrr", "/srv/private"):
                self.assertNotIn(secret, served)

    def test_list_context_and_detail_withhold_the_same_ansi_and_host_path_lines(self):
        from hermes_cli import kanban_db

        with _store() as (home, conn):
            _seed(home, conn, "t_par")
            reason = f"Which cold cases?\n\x1b[31mANSI-SECRET near {home}/kanban.db\x1b[0m\nOption 2: rebuild"
            self.assertTrue(kanban_db.block_task(conn, "t_par", reason=reason, kind="needs_input"))
            api, client = fx._client()
            raw = client.get(f"{fx.API}/v2/inbox").text
            listed = _items()["t_par"]
            status, body = _detail(item_id=listed["id"])
            self.assertEqual((status, body["item"]), (200, listed))
            self.assertEqual((listed["context"], listed["intervention"]["message_clipped"]),
                             ("Which cold cases? Option 2: rebuild", True))
            self.assertEqual((body["message"]["text"], body["message"]["withheld_lines"]),
                             ("Which cold cases?\n[redacted]\nOption 2: rebuild", 1))
            for served in (raw, json.dumps(body)):
                self.assertNotIn("ANSI-SECRET", served)
                self.assertNotIn(str(home), served)

    def test_51_runs_are_all_served_in_order_with_their_identities(self):
        from hermes_cli import kanban_db

        with _store() as (home, conn):
            _seed(home, conn, "t_runs")
            for n in range(2, 52):  # the claimed run is run 1
                conn.execute("INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, "
                             "summary) VALUES (?, ?, ?, ?, ?, ?, ?)",
                             ("t_runs", "factonio", "crashed", 1_790_000_000 + n, 1_790_000_001 + n, "crashed",
                              f"run {n}"))
            conn.commit()
            self.assertTrue(kanban_db.block_task(conn, "t_runs", reason="Which?", kind="needs_input"))
            status, body = _detail(item_id=_items()["t_runs"]["id"])
            self.assertEqual(status, 200, body)
            runs = body["runs"]
            self.assertEqual([r["index"] for r in runs], list(range(1, 52)))
            self.assertEqual([(r["summary"], r["started_ms"]) for r in runs[1:]],
                             [(f"run {n}", (1_790_000_000 + n) * 1000) for n in range(2, 52)])

    def test_every_earlier_block_of_22_is_reached_through_prior_next(self):
        from hermes_cli import kanban_db

        with _store() as (home, conn):
            _seed(home, conn, "t_hist")
            for n in range(21):  # 21 earlier blocks, each answered and unblocked (Kanban's loop guard aside)
                at = 1_700_000_000 + 100 * n
                conn.executemany("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, ?, ?, ?)",
                                 [("t_hist", "blocked", json.dumps({"reason": f"ask {n}"}), at),
                                  ("t_hist", "unblocked", None, at + 10)])
                conn.execute("INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                             ("t_hist", "tozes", f"reply {n}", at + 5))
            conn.commit()
            self.assertTrue(kanban_db.block_task(conn, "t_hist", reason="ask 21", kind="needs_input"))
            item_id = _items()["t_hist"]["id"]
            status, first = _detail(item_id=item_id)
            self.assertEqual((status, len(first["prior"]), first["prior_total"]), (200, 20, 21), first)
            status, last = _detail(item_id=item_id, prior_before=first["prior_next"])
            self.assertEqual((status, last["prior_total"], last["prior_next"], last["item"]), (200, 21, None,
                                                                                              first["item"]), last)
            oldest = last["prior"]
            self.assertEqual([(b["message"], [r["text"] for r in b["replies"]], b["closed"]["how"]) for b in oldest],
                             [("ask 0", ["reply 0"], "unblocked")])
            self.assertEqual([b["message"] for b in first["prior"]], [f"ask {n}" for n in range(20, 0, -1)])
            for params in ({"prior_before": "zz"}, {"prior_before": first["prior_next"] + "A"},
                           {"prior_before": iv.encode_prior_cursor(10 ** 9)},
                           {"prior_before": first["prior_next"], "decisions_before": iv.encode_decisions_cursor(
                               iv.decode_prior_cursor(first["prior_next"]), 1, "d_x")}):
                with self.subTest(params=params):
                    status, err = _detail(item_id=item_id, **params)
                    self.assertEqual((status, err["detail"]["code"]), (422, "invalid_request"))
                    self.assertNotIn(params["prior_before"], err["detail"]["message"])
            self.assertEqual(_detail(item_id="reply_blocked-0000000000000000", prior_before="x")[0], 422)

    def test_an_earlier_block_serves_its_oldest_50_replies_with_the_exact_total(self):
        from hermes_cli import kanban_db

        with _store() as (home, conn):
            _seed(home, conn, "t_rep")
            self.assertTrue(kanban_db.block_task(conn, "t_rep", reason="Which?", kind="needs_input"))
            for n in range(55):
                kanban_db.add_comment(conn, "t_rep", "tozes", f"reply {n}")
            kanban_db.add_comment(conn, "t_rep", "factonio", "worker note")  # the worker's own: never a reply
            self.assertTrue(kanban_db.unblock_task(conn, "t_rep"))
            kanban_db.claim_task(conn, "t_rep")
            self.assertTrue(kanban_db.block_task(conn, "t_rep", reason="Again?", kind="needs_input"))
            status, body = _detail(item_id=_items()["t_rep"]["id"])
            self.assertEqual(status, 200, body)
            prior = body["prior"][0]
            self.assertEqual(([r["text"] for r in prior["replies"]], prior["replies_total"]),
                             ([f"reply {n}" for n in range(50)], 55))


# --- re-check: `POST /v2/inbox/{item_id}/recheck` ------------------------------------------------------------------


def _drift_row(run_id: int = 3, **evidence: Any) -> dict[str, Any]:
    body = {"run_id": run_id, "checkouts": [{"repo": "acme-api", "files": ["AGENTS.md", "README.md"], "count": 2}],
            **evidence}
    return {**_row("role_drift", body, ts_ms=9_000), "id": "d_drift"}


def _recheck_row(state: str, names: list[str], ts_ms: int, request_id: str = "d_drift", **kw: Any) -> dict[str, Any]:
    evidence = {**iv.recheck_evidence(request_id, state, [os.fsencode(f) for f in names]), **kw}
    return {**_row("blocker_recheck", evidence, ts_ms=ts_ms), "id": f"d_rc{ts_ms}"}


class TestRecheckCore(unittest.TestCase):
    def test_verdict_states(self):
        self.assertEqual(iv.recheck_verdict([]), ("unavailable", []))
        self.assertEqual(iv.recheck_verdict([(b"a.md",), None]), ("unavailable", []))
        self.assertEqual(iv.recheck_verdict([(), ()]), ("cleared", []))
        self.assertEqual(iv.recheck_verdict([(b"b.md", b"a.md"), (b"a.md", b"c.md")]),
                         ("present", [b"b.md", b"a.md", b"c.md"]))
        evidence = iv.recheck_evidence("d_1", "present", [f"f{n}".encode() for n in range(60)])
        self.assertEqual((len(evidence["files"]), evidence["total"], evidence["schema"]), (50, 60, 1))
        stored = iv.recheck_evidence("d_1", "present", [b"holdout/x", b"/home/u/.hermes/x", b"x" * 5000, b" a\t"])
        self.assertEqual((stored["files"], stored["total"]), ([" a\\x09"], 4))  # withheld whole, never cut
        with self.assertRaises(ValueError):
            iv.recheck_evidence("d_1", "not_checked", [])

    def test_each_check_state_shapes_the_brief_and_only_cleared_offers_the_resume_draft(self):
        cases = {"present": (["AGENTS.md"], "found modified tracked files"), "cleared": ([], "out of date"),
                 "unavailable": (["AGENTS.md", "README.md"], "could not read the checkout")}
        for check, (facts, words) in cases.items():
            with self.subTest(check=check):
                rows = [_drift_row(), _recheck_row("present", ["X.md"], 9_500),
                        _recheck_row(check, ["AGENTS.md"] if check == "present" else [], 12_000)]
                brief = _brief(_block(3, rows, kind="block_loop_detected", recurrences=2, limit=2), status="triage")
                _validate(brief)
                cond = brief["condition"]
                self.assertEqual((cond["check"], cond["checked_ms"], cond["facts"], cond["repo"]),
                                 (check, 12_000, facts, "acme-api"))
                self.assertIn(words, brief["why"])
                self.assertEqual(brief["parked"]["code"], "block_loop")
                self.assertEqual(iv.sentence(brief), iv.SENTENCES["blocker"])
                drafts = brief["responses"]
                self.assertEqual([r["id"] for r in drafts], ["resume"] if check == "cleared" else [])
                for r in drafts:
                    self.assertIn("t_d1", r["draft"])
                    self.assertEqual((r["label"], r["effect"]), ("Draft resume request", iv.EFFECT))
                text = json.dumps({**brief, "sentence": iv.sentence(brief)}).lower()
                for word in ("reply", "discard", "revert", "delete", "clean up", "unblock"):
                    self.assertNotIn(word, text)

    def test_only_a_well_formed_unsuperseded_recheck_of_this_report_counts(self):
        drift = _drift_row()
        ignored = [_recheck_row("cleared", [], 20_000, request_id="d_other"),
                   {**_recheck_row("cleared", [], 21_000), "superseded": True},
                   _recheck_row("cleared", [], 22_000, schema=2), _recheck_row("cleared", [], 23_000, check="gone"),
                   _recheck_row("cleared", [], 24_000, total=0) | {"evidence": {**iv.recheck_evidence("d_drift", "cleared", []),
                                                                         "files": [1]}},
                   {**_recheck_row("cleared", [], 1), "ts_ms": None}]
        brief = _brief(_block(3, [drift, *ignored]))
        self.assertEqual((brief["condition"]["check"], brief["responses"]), ("not_checked", []))
        copies = _brief(_block(3, [_drift_row(copies=[{"repositories": ["x"]}]), _recheck_row("cleared", [], 30_000)]))
        self.assertEqual((copies["condition"]["check"], copies["condition"]["repo"]), ("not_checked", None))
        self.assertFalse(iv.recheckable(copies))
        self.assertTrue(iv.recheckable(_brief(_block(3, [drift]))))
        self.assertFalse(iv.recheckable(_brief(_block(3, [_row("intervention_request", _request(3))]))))

    def test_present_file_names_follow_the_served_lines_policy_and_count_what_is_withheld(self):
        names = ["ok.md", "/srv/r/leak.md", "holdout/s.md", "/home/u/.hermes/x.md", "fine.py"]
        rows = [_drift_row(), _recheck_row("present", [], 15_000, check="present", total=60,
                                           files=names + [f"n{n}" for n in range(45)] + ["bad\\", "c\nd"])]
        cond = _brief(_block(3, rows), roots=("/srv/r",))["condition"]
        self.assertEqual(cond["facts"][:2], ["ok.md", "fine.py"])
        self.assertEqual((len(cond["facts"]), cond["facts_withheld"]), (47, 3 + 2 + 8))  # not canonical: withheld
        reported = _brief(_block(3, [_drift_row(checkouts=[{"repo": "acme-api", "files": names, "count": 12}])]),
                          roots=("/srv/r",))["condition"]
        self.assertEqual((reported["facts"], reported["facts_withheld"]), (["ok.md", "fine.py"], 3 + 7))
        for text in ("/srv/r", "holdout", ".hermes"):
            self.assertNotIn(text, json.dumps(cond))

    def test_a_missing_or_malformed_count_never_reads_as_complete(self):
        names = ["a.md", "b.md"]
        for count, files, want in ((2, names, 0), (5, names, 3), (None, names, 1), ("5", names, 1), (True, names, 1),
                                   (1, names, 1), (2.0, names, 1), (3, ["a.md", 7], 2), (0, None, 1),
                                   (30, None, 30)):
            with self.subTest(count=count, files=files):
                checkout = {"repo": "acme-api", "files": files, **({} if count is None else {"count": count})}
                cond = _brief(_block(3, [_drift_row(checkouts=[checkout])]))["condition"]
                self.assertEqual((cond["facts"], cond["facts_withheld"]),
                                 ([f for f in files or () if isinstance(f, str)], want))

    def test_throttle_and_target(self):
        latest = iv.latest_recheck([_recheck_row("present", ["a"], 5_000), _recheck_row("cleared", [], 7_000)], "d_drift")
        self.assertEqual((latest["check"], latest["ts_ms"]), ("cleared", 7_000))
        self.assertTrue(iv.recheck_throttled(latest, 16_999))
        self.assertFalse(iv.recheck_throttled(latest, 17_000))
        self.assertTrue(iv.recheck_throttled(latest, 1_000))  # stamped in the future
        self.assertFalse(iv.recheck_throttled(None, 0))
        self.assertEqual(iv.recheck_result(latest, True), {"ok": True, "check": "cleared", "checked_ms": 7_000,
                                                            "throttled": True})
        event = _block(3, [])["event"]
        raw = {**_drift_row(), "evidence": {"run_id": 3, "checkouts": [{"path": "/r/a"}, {"path": "/r/a/.wt/b"}]}}
        self.assertEqual(iv.recheck_target(event, [raw]), ("d_drift", ["/r/a", "/r/a/.wt/b"]))
        for bad in ([{"path": " "}], [{"path": 3}], [], [{"files": []}], "x"):
            with self.subTest(bad=bad):
                self.assertIsNone(iv.recheck_target(event, [{**raw, "evidence": {"run_id": 3, "checkouts": bad}}]))
        self.assertIsNone(iv.recheck_target(event, [{**raw, "evidence": {**raw["evidence"], "copies": [{}]}}]))
        self.assertIsNone(iv.recheck_target({**event, "run_id": 4}, [raw]))  # an earlier run's report


def _list_worktree(root: Any, tree: Any, relative: bool = False) -> None:
    """Record ``tree`` in ``root``'s own worktree list (``.git/worktrees/<id>/gitdir``), as `git worktree add` does."""
    entry = os.path.join(root, ".git", "worktrees", os.path.basename(tree))
    os.makedirs(entry, exist_ok=True)
    target = os.path.join(tree, ".git")
    with open(os.path.join(entry, "gitdir"), "w", encoding="utf-8") as fh:
        fh.write((os.path.relpath(target, entry) if relative else target) + "\n")


def _git_checkout(path: Any) -> Any:
    from tests._harness_fixtures import _commit_all, _git

    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    for name in ("AGENTS.md", "README.md"):
        (path / name).write_text(f"# {name}\n")
    _commit_all(path, "init")
    return path


def _drift(home: Any, conn: Any, cid: str, checkouts: list[Any], offset: int = 0) -> None:
    from factonio import trail
    from hermes_cli import kanban_db

    run = _seed(home, conn, cid, offset=offset)
    trail.log_decision("role_drift", card_id=cid, workstream="ws-iv", actor="worker", phase="define", result="blocked",
                       why="drift", evidence={"run_id": run, "total": 1, "checkouts": [
                           {"path": str(p), "files": ["AGENTS.md"], "count": 1} for p in checkouts]})
    assert kanban_db.block_task(conn, cid, reason="role_drift", kind="needs_input")


def _recheck(item_id: str, body: Any = None, **kw: Any) -> tuple[int, dict[str, Any]]:
    res = fx._client()[1].post(f"{fx.API}/v2/inbox/{item_id}/recheck", **({"json": body} if body is not None else kw))
    return res.status_code, res.json()


def _rows(cid: str) -> list[dict[str, Any]]:
    from factonio import trail

    return [r for r in trail.query_decisions(card_id=cid) if r["decision"] == "blocker_recheck"]


@contextlib.contextmanager
def _clock(offset_s: float) -> Iterator[None]:
    import time as real

    now = real.time() + offset_s
    with mock.patch("time.time", return_value=now):
        yield


class TestRecheckRoute(unittest.TestCase):
    def test_present_then_cleared_after_the_throttle_and_nothing_else_changes(self):
        from hermes_cli import kanban_db

        with _store() as (home, conn):
            ti._register(home)
            local = home / "dev" / "sample"
            shutil.rmtree(local)
            _git_checkout(local)
            _drift(home, conn, "t_rc", [local])
            (local / "AGENTS.md").write_text("edited\n")
            item = _items()["t_rc"]
            [act] = item["actions"]
            self.assertEqual((act["kind"], act["enabled"], act["confirmation"], act["endpoint"], act["method"]),
                             ("recheck_blocker", True, "none", f"/v2/inbox/{item['id']}/recheck", "POST"))
            self.assertEqual(item["intervention"]["condition"]["check"], "not_checked")
            self.assertEqual(_rows("t_rc"), [])  # a read never re-checks
            before = (conn.execute("SELECT status, current_run_id FROM tasks WHERE id='t_rc'").fetchone(),
                      conn.execute("SELECT COUNT(*) FROM task_events").fetchone(), _git_state(local))
            status, body = _recheck(item["id"], {"confirmed": True})
            self.assertEqual((status, body["check"], body["throttled"], body["ok"]), (200, "present", False, True))
            present = _items()["t_rc"]
            cond = present["intervention"]["condition"]
            self.assertEqual((cond["check"], cond["checked_ms"], cond["facts"]), ("present", body["checked_ms"],
                                                                                 ["AGENTS.md"]))
            self.assertEqual((present["id"], present["lane"], present["intervention"]["responses"]),
                             (item["id"], "needs_you", []))
            (local / "AGENTS.md").write_text("# AGENTS.md\n")
            status, again = _recheck(item["id"])  # within 10 s: the stored result, no row
            self.assertEqual((status, again), (200, {**body, "throttled": True}))
            self.assertEqual(len(_rows("t_rc")), 1)
            with _clock(11):
                status, cleared = _recheck(item["id"], {})
            self.assertEqual((status, cleared["check"], cleared["throttled"]), (200, "cleared", False))
            done = _items()["t_rc"]
            self.assertEqual((done["lane"], done["needs_you"], done["intervention"]["condition"]["check"],
                              [r["id"] for r in done["intervention"]["responses"]]),
                             ("needs_you", True, "cleared", ["resume"]))
            self.assertIn("out of date", done["intervention"]["why"])
            rows = _rows("t_rc")
            self.assertEqual([(r["actor"], r["result"], r["evidence"]["check"]) for r in rows],
                             [("human", "recorded", "cleared"), ("human", "recorded", "present")])
            self.assertNotIn(str(home), json.dumps(rows))
            after = (conn.execute("SELECT status, current_run_id FROM tasks WHERE id='t_rc'").fetchone(),
                     conn.execute("SELECT COUNT(*) FROM task_events").fetchone(), _git_state(local))
            self.assertEqual(before[:2], after[:2])  # no unblock, resume or event
            self.assertEqual(before[2][0], after[2][0])  # the index file is untouched
            self.assertEqual(kanban_db.get_task(conn, "t_rc").status, "blocked")

    def test_contract_errors(self):
        from factonio import trail

        with _store() as (home, conn):
            ti._register(home)
            local = home / "dev" / "sample"
            shutil.rmtree(local)
            _git_checkout(local)
            _drift(home, conn, "t_rc", [local])
            run = _seed(home, conn, "t_dec", offset=1)
            trail.log_decision("intervention_request", card_id="t_dec", workstream="ws-iv", actor="worker",
                               why="ask", result="recorded", evidence=_request(run))
            from hermes_cli import kanban_db
            self.assertTrue(kanban_db.block_task(conn, "t_dec", reason="Which?", kind="needs_input"))
            items = _items()
            rc, dec = items["t_rc"]["id"], items["t_dec"]["id"]
            self.assertEqual(items["t_dec"]["actions"], [])
            cases = [(rc, {"why": "x"}, 422, "invalid_request"), (rc, {"confirmed": False}, 422, "invalid_request"),
                     (rc, [1], 422, "invalid_request"), ("REPLY-x", {}, 422, "invalid_request"),
                     ("reply_blocked-0000000000000000", {}, 404, "not_found"), (dec, {}, 409, "not_recheckable")]
            for item_id, body, code, name in cases:
                with self.subTest(item_id=item_id, body=body):
                    status, res = _recheck(item_id, body)
                    self.assertEqual((status, res["detail"]["code"]), (code, name))
            status, res = _recheck(rc, content=b"{bad", headers={"content-type": "application/json"})
            self.assertEqual((status, res["detail"]["code"]), (422, "invalid_request"))
            with mock.patch("factonio.config.config.in_worker_context", return_value=True):
                status, res = _recheck(rc, {"confirmed": True})
            self.assertEqual((status, res["detail"]["code"]), (403, "forbidden"))
            self.assertEqual(_rows("t_rc"), [])
            status = fx._client()[1].get(f"{fx.API}/status").json()
            self.assertIn("v2_recheck_blocker", status["capabilities"])
            path = trail.trail_db_path()
            saved = path.read_bytes()
            path.write_bytes(b"\x00garbage" * 512)
            status, res = _recheck(rc, {})
            self.assertEqual((status, res["detail"]["code"]), (503, "store_unavailable"))
            self.assertNotIn(str(home), json.dumps(res))
            path.write_bytes(saved)

    def test_only_registered_checkouts_are_ever_read(self):
        with _store() as (home, conn):
            ti._register(home)
            local = home / "dev" / "sample"
            shutil.rmtree(local)
            _git_checkout(local)
            outside = _git_checkout(home / "outside")
            (outside / "AGENTS.md").write_text("edited\n")
            (local / "inner").mkdir()
            (local / "inner" / "link").symlink_to(outside, target_is_directory=True)
            (home / "alias").symlink_to(local, target_is_directory=True)
            gitfile = local / ".worktrees" / "t_gf"
            gitfile.mkdir(parents=True)
            (gitfile / "AGENTS.md").write_text("edited\n")
            (gitfile / ".git").write_text(f"gitdir: {outside / '.git'}\n")
            _list_worktree(local, gitfile)
            _list_worktree(local, home / "alias" / "t_lw")  # listed literally, but through a symlinked component
            cases = {"t_out": [outside], "t_sym": [local / "inner" / "link"], "t_mix": [local, outside],
                     "t_rel": ["dev/sample"], "t_sub": [local / "inner"], "t_dot": [f"{local}/inner/.."],
                     "t_alias": [home / "alias"], "t_unl": [local / ".worktrees" / "t_unlisted"],
                     "t_lw": [home / "alias" / "t_lw"]}
            for n, (cid, paths) in enumerate(cases.items()):
                _drift(home, conn, cid, paths, offset=n)
            _drift(home, conn, "t_gf", [gitfile], offset=20)
            items = _items()
            with mock.patch("factonio.foundation.git_cli.run_git_ro", side_effect=AssertionError("git ran")):
                for cid in cases:
                    with self.subTest(cid=cid):
                        item = items[cid]
                        self.assertIsNone(item["intervention"]["condition"]["repo"])
                        self.assertEqual(item["actions"], [])
                        status, res = _recheck(item["id"], {})
                        self.assertEqual((status, res["detail"]["code"]), (409, "not_recheckable"))
                        detail = fx._client()[1].get(f"{fx.API}/v2/inbox/{item['id']}").json()["item"]
                        self.assertEqual((detail["intervention"]["condition"]["repo"], detail["actions"]), (None, []))
                # a worktree git lists whose gitfile points outside: served, but never read
                self.assertEqual(items["t_gf"]["intervention"]["condition"]["repo"], "acme-sample")
                status, res = _recheck(items["t_gf"]["id"], {})
            self.assertEqual((status, res["check"]), (200, "unavailable"))
            self.assertEqual([r["card_id"] for r in _rows("t_gf")], ["t_gf"])
            for cid in cases:
                self.assertEqual(_rows(cid), [])

    def test_git_storage_not_proven_self_contained_is_unavailable_and_git_never_runs(self):
        from tests._harness_fixtures import _commit_all, _git

        def move_out(rel: str) -> Any:
            def redirect(local: Any, ext: Any) -> None:
                inside = local / ".git" / rel
                shutil.move(str(inside), str(ext / rel.replace("/", "_")))
                inside.symlink_to(ext / rel.replace("/", "_"))
            return redirect

        def fanout(local: Any, ext: Any) -> None:
            move_out("objects/" + next(d for d in os.listdir(local / ".git" / "objects") if len(d) == 2))(local, ext)

        def pointer(rel: str, text: str) -> Any:
            return lambda local, ext: (local / ".git" / rel).write_text(text.format(ext=ext))

        def symlinked_git(local: Any, ext: Any) -> None:
            shutil.move(str(local / ".git"), str(ext / "git"))
            (local / ".git").symlink_to(ext / "git", target_is_directory=True)

        def gitfile(local: Any, ext: Any) -> None:
            shutil.move(str(local / ".git"), str(ext / "git"))
            (local / ".git").write_text(f"gitdir: {ext / 'git'}\n")

        redirects = {
            "objects": move_out("objects"), "objects/pack": move_out("objects/pack"), "fan-out": fanout,
            "refs": move_out("refs/heads"), "index": move_out("index"), ".git itself": symlinked_git,
            "gitfile": gitfile, "commondir": pointer("commondir", "{ext}\n"),
            "relative commondir": pointer("commondir", "../../ext/.git\n"),
            "alternates": pointer("objects/info/alternates", "{ext}\n"), "grafts": pointer("info/grafts", "x\n"),
            "config include": pointer("config", "[include]\n\tpath = {ext}/cfg\n"),
            "fifo": lambda local, ext: os.mkfifo(local / ".git" / "info" / "attributes"),
            "budget": lambda local, ext: None,
        }
        with _store() as (home, conn):
            ti._register(home)
            local, ext = home / "dev" / "sample", home / "ext"
            for n, (name, redirect) in enumerate(redirects.items()):
                with self.subTest(redirect=name):
                    shutil.rmtree(local, ignore_errors=True)
                    shutil.rmtree(ext, ignore_errors=True)
                    ext.mkdir()
                    _git_checkout(local)
                    _git(local, "gc", "-q")  # a pack beside a loose object
                    (local / "README.md").write_text("again\n")
                    _commit_all(local, "loose")
                    redirect(local, ext)
                    _drift(home, conn, f"t_sx{n}", [local], offset=n)
                    item = _items()[f"t_sx{n}"]
                    self.assertEqual(item["intervention"]["condition"]["repo"], "acme-sample")
                    budget = 1 if name == "budget" else 100_000
                    with mock.patch("subprocess.run", side_effect=AssertionError("git ran")) as run, \
                            mock.patch("subprocess.Popen", side_effect=AssertionError("git ran")) as popen, \
                            mock.patch("factonio.foundation.git_storage.MAX_STORAGE_ENTRIES", budget):
                        status, res = _recheck(item["id"], {})
                    self.assertEqual((status, res["check"], run.called, popen.called), (200, "unavailable", False, False))
            shutil.rmtree(local)
            _git_checkout(local)  # controls: a clean root, then a dirty root, then a dirty listed worktree
            linked = local / ".worktrees" / "t_ok"
            _git(local, "worktree", "add", "-q", str(linked))
            (linked / "README.md").write_text("edited\n")
            for n, (paths, want) in enumerate((([local], "cleared"), ([local], "present"), ([linked], "present"))):
                if n == 1:
                    (local / "AGENTS.md").write_text("edited\n")
                _drift(home, conn, f"t_ok{n}", paths, offset=40 + n)
                self.assertEqual(_recheck(_items()[f"t_ok{n}"]["id"], {}), (200, mock.ANY))
                self.assertEqual(_rows(f"t_ok{n}")[0]["evidence"]["check"], want)

    def test_an_embedded_repository_without_gitmodules_is_unavailable_never_cleared(self):
        from tests._harness_fixtures import _commit_all, _git

        with _store() as (home, conn):
            ti._register(home)
            local = home / "dev" / "sample"
            shutil.rmtree(local)
            _git_checkout(local)
            nested = _git_checkout(local / "nested")
            _commit_all(local, "embed")  # a mode-160000 gitlink, no .gitmodules
            self.assertIn("160000", _git(local, "ls-files", "-s", "nested"))
            self.assertFalse((local / ".gitmodules").exists())
            (nested / "AGENTS.md").write_text("edited inside\n")
            _drift(home, conn, "t_emb", [local])
            item_id = _items()["t_emb"]["id"]
            status, res = _recheck(item_id, {})
            self.assertEqual((status, res["check"]), (200, "unavailable"))
            brief = _items()["t_emb"]["intervention"]
            self.assertEqual((brief["condition"]["check"], brief["responses"]), ("unavailable", []))

    def test_a_linked_worktree_of_the_registered_checkout_is_read(self):
        from tests._harness_fixtures import _git

        with _store() as (home, conn):
            ti._register(home)
            local = home / "dev" / "sample"
            shutil.rmtree(local)
            _git_checkout(local)
            linked = local / ".worktrees" / "t_wt"
            _git(local, "worktree", "add", "-q", str(linked))
            (linked / "README.md").write_text("edited\n")
            _drift(home, conn, "t_wt", [linked])
            status, res = _recheck(_items()["t_wt"]["id"], {})
            self.assertEqual((status, res["check"]), (200, "present"))
            self.assertEqual(_rows("t_wt")[0]["evidence"]["files"], ["README.md"])

    def test_nested_registered_checkout_is_read_and_the_outer_one_is_not(self):
        from factonio.repos import add_repo

        with _store() as (home, conn):
            ti._register(home)
            outer = home / "dev" / "sample"
            shutil.rmtree(outer)
            _git_checkout(outer)
            inner = _git_checkout(outer / "vendor" / "inner")
            add_repo("acme/inner", local_path=str(inner), clone=False, inspect_remote=False)
            (outer / "README.md").write_text("outer edit\n")
            _drift(home, conn, "t_in", [inner])
            item = _items()["t_in"]
            self.assertEqual(item["intervention"]["condition"]["repo"], "acme-inner")
            status, res = _recheck(item["id"], {})
            self.assertEqual((status, res["check"]), (200, "cleared"))

    def test_checkout_config_never_runs_hooks_filters_or_fsmonitor(self):
        from tests._harness_fixtures import _commit_all, _git

        with _store() as (home, conn):
            ti._register(home)
            local = home / "dev" / "sample"
            shutil.rmtree(local)
            _git_checkout(local)
            marks, hooks = home / "probe-marks", home / "probe-hooks"
            marks.mkdir()
            hooks.mkdir()
            hook = home / "probe-hook.sh"
            hook.write_text(f'#!/bin/sh\ntouch {shlex.quote(str(marks))}/"$(basename "$0")-$$"\ncat\n')
            hook.chmod(0o755)
            for name in ("post-index-change", "reference-transaction", "pre-commit"):
                (hooks / name).symlink_to(hook)
            (local / ".gitattributes").write_text("*.md filter=evil\n")
            _commit_all(local, "attrs")
            for key, value in (("core.fsmonitor", str(hook)), ("core.hooksPath", str(hooks)),
                               ("filter.evil.clean", str(hook)), ("filter.evil.process", str(hook)),
                               ("filter.evil.required", "true"), ("core.untrackedCache", "true")):
                _git(local, "config", key, value)
            os.utime(local / "README.md", (1, 1))  # stat-dirty: git would ask the clean filter
            (local / "AGENTS.md").write_text("edited\n")
            _drift(home, conn, "t_cfg", [local])
            index = (local / ".git" / "index").stat()
            status, res = _recheck(_items()["t_cfg"]["id"], {})
            self.assertEqual(status, 200, res)
            self.assertEqual(sorted(os.listdir(marks)), [])
            self.assertEqual(res["check"], "present")
            self.assertEqual(_rows("t_cfg")[0]["evidence"]["files"], ["AGENTS.md"])  # README.md: same bytes
            self.assertFalse((local / ".git" / "index.lock").exists())
            self.assertEqual(((local / ".git" / "index").stat().st_mtime_ns, (local / ".git" / "index").stat().st_size),
                             (index.st_mtime_ns, index.st_size))
            from factonio.foundation.git_cli import clean_git_env, run_git

            run_git(["status", "--porcelain"], cwd=local, env=clean_git_env())  # negative control: plain git runs it
            self.assertTrue(os.listdir(marks))

    def test_concurrent_calls_write_exactly_one_row(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor

        with _store() as (home, conn):
            ti._register(home)
            local = home / "dev" / "sample"
            shutil.rmtree(local)
            _git_checkout(local)
            _drift(home, conn, "t_cc", [local])
            item_id = _items()["t_cc"]["id"]
            api = fx._client()[0]
            ctl, real_load, barrier = api._control_actions, api._load_inbox, threading.Barrier(6)

            def load(*a: Any) -> Any:  # all 6 calls meet inside the route, past validation, before any re-check
                barrier.wait(30)
                return real_load(*a)

            with mock.patch.object(api, "_load_inbox", load), \
                    mock.patch.object(ctl, "_modified_now", wraps=ctl._modified_now) as git, \
                    mock.patch.object(ctl._trail, "log_decision_once", wraps=ctl._trail.log_decision_once) as write, \
                    ThreadPoolExecutor(6) as pool:
                out = list(pool.map(lambda _: _recheck(item_id, {}), range(6)))
            self.assertEqual([r for r in out if r[0] != 200], [])  # every status and body that is not a 200
            self.assertEqual({(b["check"], b["checked_ms"]) for _, b in out}, {("cleared", out[0][1]["checked_ms"])})
            self.assertEqual(sorted(b["throttled"] for _, b in out), [False] + [True] * 5)
            self.assertEqual((git.call_count, write.call_count), (1, 1))  # losers never run git or wait to write
            self.assertEqual(len(_rows("t_cc")), 1)

    def test_a_capped_guard_report_counts_every_name_not_served_on_list_detail_and_unavailable(self):
        from factonio.entrypoints import agent_tools
        from factonio.orchestrator import define_guardrails as dg
        from hermes_cli import kanban_db

        with _store() as (home, conn):
            ti._register(home)
            local = home / "dev" / "sample"  # a stub `.git` directory: a re-check cannot read it
            leaks = [f"{local}/leak{n}.md" for n in range(3)]  # host paths: never served
            reports = {"t_cap": ([f"f{n:02}.md" for n in range(30)], 20, 10),
                       "t_mix": (leaks + [f"f{n:02}.md" for n in range(27)], 20 + 3, 7)}
            for n, (cid, (files, _, _)) in enumerate(reports.items()):
                card = mock.Mock(card_id=cid, workstream="ws-iv")
                drift = dg.RoleDrift(modified=((local, tuple(files)),))
                run = _seed(home, conn, cid, offset=n)
                with mock.patch.object(agent_tools, "_ROLE_DRIFT_LOGGED", set()), \
                        mock.patch.dict(os.environ, {"HERMES_KANBAN_RUN_ID": str(run)}):
                    agent_tools._log_role_drift_once(card, drift)
                self.assertTrue(kanban_db.block_task(conn, cid, reason="role_drift", kind="needs_input"))
            items = _items()
            for cid, (files, withheld, served) in reports.items():
                with self.subTest(cid=cid):
                    item = items[cid]
                    detail = fx._client()[1].get(f"{fx.API}/v2/inbox/{item['id']}").json()["item"]
                    for cond in (item["intervention"]["condition"], detail["intervention"]["condition"]):
                        self.assertEqual((cond["repo"], len(cond["facts"]), cond["facts_withheld"]),
                                         ("acme-sample", served, withheld))
                        self.assertEqual(len(cond["facts"]) + cond["facts_withheld"], len(files))
                    self.assertEqual(_recheck(item["id"], {}), (200, mock.ANY))
                    cond = _items()[cid]["intervention"]["condition"]
                    self.assertEqual((cond["check"], len(cond["facts"]), cond["facts_withheld"]),
                                     ("unavailable", served, withheld))
                    self.assertNotIn(str(home), json.dumps(cond))

    def test_unreadable_checkouts_are_unavailable(self):
        with _store() as (home, conn):
            ti._register(home)
            local = home / "dev" / "sample"  # a stub `.git` directory: git cannot read it
            _list_worktree(local, local / ".worktrees" / "missing")  # listed by git, gone from disk
            _drift(home, conn, "t_un", [local, local / ".worktrees" / "missing"])
            status, res = _recheck(_items()["t_un"]["id"], {})
            self.assertEqual((status, res["check"]), (200, "unavailable"))
            cond = _items()["t_un"]["intervention"]["condition"]
            self.assertEqual((cond["check"], cond["facts"]), ("unavailable", ["AGENTS.md", "AGENTS.md"]))

    def test_whitespace_byte_and_backslash_names_stay_six_distinct_facts_on_list_detail_and_recheck(self):
        from tests._harness_fixtures import _commit_all

        with _store() as (home, conn):
            ti._register(home)
            local = home / "dev" / "sample"
            shutil.rmtree(local)
            _git_checkout(local)
            raws = [b" a b.md", b"a  b.md", b"a b.md", b"a b.md ", b"byte\\xff.md", b"byte\xff.md"]  # sorted bytes
            for raw in raws:
                (local / os.fsdecode(raw)).write_text("x\n")
            _commit_all(local, "names")
            for raw in raws:
                (local / os.fsdecode(raw)).write_text("y\n")
            _drift(home, conn, "t_nm", [local])
            item = _items()["t_nm"]
            self.assertEqual(_recheck(item["id"], {})[1]["check"], "present")
            served = [" a b.md", "a  b.md", "a b.md", "a b.md ", "byte\\\\xff.md", "byte\\xff.md"]
            [row] = _rows("t_nm")
            self.assertEqual((row["evidence"]["files"], row["evidence"]["total"]), (served, 6))
            detail = fx._client()[1].get(f"{fx.API}/v2/inbox/{item['id']}").json()["item"]
            for cond in (_items()["t_nm"]["intervention"]["condition"], detail["intervention"]["condition"]):
                self.assertEqual((cond["facts"], len(set(cond["facts"])), cond["facts_withheld"]), (served, 6, 0))
            self.assertEqual([path_bytes(f) for f in served], raws)

    def test_list_reads_keep_a_constant_query_count_with_recheck_rows(self):
        from factonio import trail

        counts = []
        for size in (5, 50):
            with _store() as (home, conn):
                for n in range(size):
                    _drift(home, conn, f"t_q{n}", [home / "dev" / "sample"], offset=n)
                    rid = next(r["id"] for r in trail.query_decisions(card_id=f"t_q{n}") if r["decision"] == "role_drift")
                    trail.log_decision("blocker_recheck", card_id=f"t_q{n}", actor="human", result="recorded", why="x",
                                       evidence=iv.recheck_evidence(rid, "present", [b"AGENTS.md"]))
                statements: list[str] = []
                with mock.patch.object(sqlite3, "connect", _traced(statements)):
                    items = _items()
                self.assertEqual({i["intervention"]["condition"]["check"] for i in items.values()}, {"present"})
                counts.append(len([s for s in statements if "blocker_recheck" in s]))
        self.assertEqual(counts[0], counts[1])
        self.assertGreater(counts[0], 0)


def _traced(statements: list[str]) -> Any:
    real = sqlite3.connect

    def connect(*args: Any, **kw: Any) -> sqlite3.Connection:
        db = real(*args, **kw)
        db.set_trace_callback(statements.append)
        return db
    return connect


def _git_state(repo: Any) -> tuple[Any, ...]:
    index = repo / ".git" / "index"
    return ((index.stat().st_mtime_ns, index.read_bytes()), sorted(os.listdir(repo / ".git")))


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
