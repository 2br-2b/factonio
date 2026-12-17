"""Owner countersign of a rejected / inconclusive verification round (`trail.countersign`)."""

from __future__ import annotations

import json
import sys
import unittest
from unittest.mock import ANY
from typing import Any

from tests._env import PLUGIN_ROOT, init_trail_store, isolated_hermes_home
from tests.test_trail import _no_worker_env, _tools, _trail_api

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))


_HEAD = "a" * 40
_CS_EVIDENCE = {"repo": "acme/sample", "forge": "github", "change_id": 7, "head_sha": _HEAD, "base_branch": "main",
                "verify_card_ids": ["t_vb", "t_va"], "panel_id": None,
                "verdicts": {"t_va": "reject", "t_vb": "inconclusive"}, "panel_consensus": None, "live_state": "open"}


class TestCountersignCore(unittest.TestCase):
    """`trail.countersign`: strict evidence builder, pure coverage predicate, read-only finder, reserved name."""

    def _countersign(self, *, actor: str = "cli", supersedes_id: Any = None, result: str = "countersigned",
                     **evidence: Any) -> dict[str, Any]:
        from factonio import trail
        from factonio.trail import countersign as cs

        ev = cs.build_countersign_evidence(**{**_CS_EVIDENCE, **evidence})
        return trail.log_decision(cs.COUNTERSIGN_DECISION, workstream="ws-1", repo_slug="acme-sample",
                                  phase="merge", card_id=ev["verify_card_ids"][0] if ev["verify_card_ids"] else "",
                                  actor=actor, why="owner accepts the risk", evidence=ev, result=result,
                                  supersedes_id=supersedes_id)

    def test_build_evidence_is_strict_and_canonical(self):
        from factonio import trail
        from factonio.trail import countersign as cs

        ev = cs.build_countersign_evidence(**{**_CS_EVIDENCE, "head_sha": "A" * 40})
        self.assertEqual(ev, {"schema_version": 1, "repo": "acme/sample", "forge": "github", "change_id": 7,
                              "head_sha": _HEAD, "base_branch": "main", "verify_card_ids": ["t_va", "t_vb"],
                              "panel_id": None, "verdicts": {"t_va": "reject", "t_vb": "inconclusive"},
                              "panel_consensus": None, "live_state": "open"})
        panel = cs.build_countersign_evidence(**{**_CS_EVIDENCE, "verify_card_ids": [], "verdicts": {},
                                                    "panel_id": "vp_abc", "panel_consensus": "reject",
                                                    "live_state": None, "base_branch": None})
        self.assertEqual((panel["verify_card_ids"], panel["panel_id"], panel["panel_consensus"]), ([], "vp_abc", "reject"))
        local = cs.build_countersign_evidence(**{**_CS_EVIDENCE, "forge": "local", "change_id": "feat/x"})
        self.assertEqual(local["change_id"], "feat/x")
        self.assertEqual(cs.COUNTERSIGN_ACTORS, ("cli", "human"))
        self.assertIn(cs.COUNTERSIGN_DECISION, trail.RESERVED_SYSTEM_DECISIONS)
        bad = [
            {"repo": "sample"}, {"repo": "/srv/acme/sample"}, {"repo": "acme/holdout"}, {"repo": None},
            {"forge": "bitbucket"}, {"forge": None},
            {"change_id": 0}, {"change_id": True}, {"change_id": "feat/x"}, {"change_id": 7.0},
            {"forge": "local", "change_id": "HEAD"}, {"forge": "local", "change_id": 7},
            {"head_sha": "a" * 12}, {"head_sha": f" {_HEAD}"}, {"head_sha": None}, {"head_sha": float("nan")},
            {"base_branch": "-x"}, {"base_branch": " main"}, {"base_branch": ""},
            {"verify_card_ids": "t_va"}, {"verify_card_ids": ["t_va", "t_va"], "verdicts": {"t_va": "reject"}},
            {"verify_card_ids": ["t va"], "verdicts": {"t va": "reject"}},
            {"verify_card_ids": ["holdout_x"], "verdicts": {"holdout_x": "reject"}},
            {"verify_card_ids": ["t\x00"], "verdicts": {"t\x00": "reject"}},
            {"verify_card_ids": [7], "verdicts": {7: "reject"}},
            {"verify_card_ids": [f"t_{i}" for i in range(21)], "verdicts": {f"t_{i}": "reject" for i in range(21)}},
            {"verify_card_ids": [], "verdicts": {}},
            {"verdicts": {"t_va": "reject"}}, {"verdicts": {"t_va": "reject", "t_vb": "pass"}}, {"verdicts": None},
            {"panel_consensus": "reject"}, {"panel_id": "vp_abc"}, {"panel_id": "vp_abc", "panel_consensus": "pass"},
            {"panel_id": "", "panel_consensus": "reject"}, {"panel_id": "/srv/x", "panel_consensus": "reject"},
            {"live_state": "closed"}, {"live_state": ""},
        ]
        for change in bad:
            with self.subTest(change=change), self.assertRaises(ValueError):
                cs.build_countersign_evidence(**{**_CS_EVIDENCE, **change})
        for why in ("x" * 4000, " ok "):
            self.assertEqual(cs.validate_countersign_why(why), why)
        for why in ("", "   ", None, 5, "a\x00b", "x" * 4001):
            with self.subTest(why=why), self.assertRaises(ValueError):
                cs.validate_countersign_why(why)

    def test_covers_only_an_active_owner_row_pinned_to_the_exact_failing_set(self):
        from factonio.trail import countersign as cs

        ev = cs.build_countersign_evidence(**_CS_EVIDENCE)
        row = {"decision": "countersign_rejection", "result": "countersigned", "is_superseded": False, "actor": "cli",
               "evidence": ev}
        target = {"repo": "Acme/Sample", "change_id": 7, "head_sha": "A" * 40, "failing_card_ids": ["t_va", "t_vb"],
                  "panel_id": None}
        self.assertTrue(cs.countersign_covers(row, **target))
        self.assertTrue(cs.countersign_covers({**row, "actor": "human"}, **target))
        self.assertTrue(cs.countersign_covers(row, **{**target, "failing_card_ids": ("t_va",)}))
        for change in ({"decision": "countersign"}, {"result": "revoked"}, {"is_superseded": True},
                       {"is_superseded": None}, {"actor": "worker"}, {"actor": "orchestrator"}, {"evidence": None},
                       {"evidence": {**ev, "schema_version": 2}}, {"evidence": {**ev, "verify_card_ids": "t_va t_vb"}},
                       {"evidence": {**ev, "head_sha": "a" * 12}}):
            with self.subTest(row=change):
                self.assertFalse(cs.countersign_covers({**row, **change}, **target))
        for change in ({"repo": "acme/other"}, {"repo": "acme-sample"}, {"repo": None}, {"change_id": 8},
                       {"change_id": "7"}, {"change_id": True}, {"head_sha": "b" * 40}, {"head_sha": "a" * 12},
                       {"failing_card_ids": ["t_va", "t_vc"]}, {"failing_card_ids": []}, {"failing_card_ids": "t_va"},
                       {"failing_card_ids": [None]}, {"panel_id": "vp_abc"}, {"panel_id": ""}):
            with self.subTest(target=change):
                self.assertFalse(cs.countersign_covers(row, **{**target, **change}))
        panel_ev = cs.build_countersign_evidence(**{**_CS_EVIDENCE, "panel_id": "vp_abc", "panel_consensus": "reject"})
        panel_row = {**row, "evidence": panel_ev}
        self.assertTrue(cs.countersign_covers(panel_row, **{**target, "failing_card_ids": [], "panel_id": "vp_abc"}))
        self.assertFalse(cs.countersign_covers(panel_row, **{**target, "failing_card_ids": [], "panel_id": "vp_new"}))
        self.assertFalse(cs.countersign_covers(row, **{**target, "failing_card_ids": [], "panel_id": "vp_abc"}))
        local = {**row, "evidence": cs.build_countersign_evidence(**{**_CS_EVIDENCE, "forge": "local",
                                                                         "change_id": "feat/x"})}
        self.assertTrue(cs.countersign_covers(local, **{**target, "change_id": "feat/x"}))
        self.assertFalse(cs.countersign_covers(local, **{**target, "change_id": "feat/y"}))

    def test_covers_identically_before_and_after_public_governing_projection(self):
        from factonio import trail
        from factonio.metrics.workstream_summary import public_governing_row
        from factonio.trail import countersign as cs

        target = {"repo": "acme/sample", "change_id": 7, "head_sha": _HEAD, "failing_card_ids": ["t_va", "t_vb"],
                  "panel_id": None}
        with isolated_hermes_home():
            stored = self._countersign()
            found = cs.find_countersigns("acme/sample", 7)
            governing = trail.governing_decisions_from_trail(["ws-1"])["ws-1"]
            assert found is not None and governing is not None
            raw = next(r for r in governing if r["id"] == stored["id"])
            self.assertEqual([r["id"] for r in found], [stored["id"]])
            public = public_governing_row(raw)
            self.assertNotIn("schema_version", public["evidence"])
            for row in (found[0], raw, public):
                with self.subTest(row=row is public):
                    self.assertTrue(cs.countersign_covers(row, **target))
                    self.assertFalse(cs.countersign_covers(row, **{**target, "head_sha": "b" * 40}))
            for version in (2, 0, None, True, "1", 1.0):
                with self.subTest(schema_version=version):
                    for row in (raw, public):
                        bad = {**row, "evidence": {**row["evidence"], "schema_version": version}}
                        self.assertFalse(cs.countersign_covers(bad, **target))

    def test_find_is_read_only_target_filtered_and_fails_closed(self):
        from factonio import trail
        from factonio.trail import countersign as cs

        with isolated_hermes_home(fresh=True) as home:
            db = trail.trail_db_path()
            self.assertEqual(cs.find_countersigns("acme/sample", 7), [])
            self.assertFalse(db.exists(), "a missing trail.db is never created")
            for repo, change in (("sample", 7), ("acme/sample", 0), ("acme/sample", True), ("acme/sample", "HEAD")):
                with self.subTest(repo=repo, change=change), self.assertRaises(ValueError):
                    cs.find_countersigns(repo, change)
            init_trail_store()  # a fresh install: Workstream start is the only creator of trail.db
            first = self._countersign()
            revoked = self._countersign(supersedes_id=first["id"], result="revoked", actor="human")
            again = self._countersign(head_sha="b" * 40)
            self._countersign(change_id=8)
            self._countersign(repo="acme/other")
            trail.log_decision("countersign", why="free-form note", evidence=dict(_CS_EVIDENCE))
            found = cs.find_countersigns("ACME/Sample", 7)
            assert found is not None
            self.assertEqual([r["id"] for r in found], [again["id"], revoked["id"], first["id"]])
            self.assertEqual([r["is_superseded"] for r in found], [False, False, True])
            covering = [r["id"] for r in found if cs.countersign_covers(
                r, repo="acme/sample", change_id=7, head_sha="b" * 40, failing_card_ids=["t_va"], panel_id=None)]
            self.assertEqual(covering, [again["id"]])
            self.assertEqual(cs.find_countersigns("acme/sample", "7"), [])
            findings = trail.audit_trail_evidence()["findings"]
            self.assertEqual([f["kind"] for f in findings if f.get("decision_id") in {again["id"], first["id"]}], [])
            before = db.read_bytes()
            cs.find_countersigns("acme/sample", 7)
            self.assertEqual(db.read_bytes(), before)
            for shape in ("dir", "corrupt"):
                path = home / f"{shape}.db"
                path.mkdir() if shape == "dir" else path.write_bytes(b"not a database" * 100)
                self.assertIsNone(cs.find_countersigns("acme/sample", 7, db_path=path), shape)

    def test_public_surfaces_never_log_or_supersede_a_countersign(self):
        from factonio import trail

        with isolated_hermes_home(), _no_worker_env():
            row = self._countersign()
            for decision, sup in (("note", row["id"]), ("countersign_rejection", None), (" Countersign_Rejection", None),
                                  ("countersign_specialist", None), ("COUNTERSIGN_SPECIALIST ", None)):
                with self.subTest(decision=decision), self.assertRaisesRegex(ValueError, "reserved"):
                    trail.log_decision(decision, why="forged", supersedes_id=sup, reject_reserved=True)
            out = json.loads(_tools()["factonio_log_decision"]["handler"](
                {"decision": "note", "why": "hide it", "supersedes_id": row["id"]}))
            self.assertFalse(out["ok"], out)
            res = _trail_api("factonio_test_countersign_reserved").post(
                "/api/plugins/factonio/trail/decisions",
                json={"decision": "note", "phase": "merge", "why": "hide it", "confirmed": True,
                      "supersedes_id": row["id"]})
            self.assertEqual((res.status_code, "reserved" in res.text), (422, True), res.text)
            self.assertFalse(trail.get_decision(row["id"])["is_superseded"])
            self.assertEqual(len(trail.query_decisions()), 1)
            self.assertFalse(any("countersign" in name for name in _tools()), "no agent tool writes a countersign")


_PR_REPO, _PR = "acme/sample", 21


class _FakeForge:
    """`repos.countersign.repo_forge` stand-in: one live PR #21 (``state`` / ``head``) or a forge failure."""

    def __init__(self, state: str = "open", head: str = _HEAD, error: bool = False) -> None:
        self.state, self.head, self.error, self.calls = state, head, error, 0

    def __call__(self, entry: Any) -> "_FakeForge":
        return self

    def inspect_change(self, repo: Any, change_id: Any, **kw: Any) -> Any:
        from factonio.foundation.ports import ChangeState, ForgeError

        self.calls += 1
        if self.error:
            raise ForgeError("gh: connection refused")
        return ChangeState(forge="github", change_id=change_id, state=self.state, head_sha=self.head,
                           head_branch="feat/a", base_branch="main", url=f"https://github.com/{_PR_REPO}/pull/{_PR}")


class TestCountersignLandFlow(unittest.TestCase):
    """Owner countersign (`repos.countersign`) and its Merge Gate acceptance / out-of-band reconciliation."""

    def setUp(self) -> None:
        import contextlib

        from tests.test_merge_method_and_ask_defaults import _register

        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.home = stack.enter_context(isolated_hermes_home())
        stack.enter_context(_no_worker_env())
        _register(self.home, checkout=False)

    def _round(self, code: str = "pass", behavior: str = "reject", head: str = _HEAD) -> tuple[str, str]:
        from tests._repo_fixtures import _complete
        from tests.test_merge_method_and_ask_defaults import _spawn_row, _verify_card

        ids = _verify_card("code"), _verify_card("behavior")
        _complete(ids[0], code)
        _complete(ids[1], behavior)
        _spawn_row(verify_code_task_id=ids[0], verify_behavior_task_id=ids[1], head_sha=head)
        return ids

    def _countersign(self, forge: Any = None, **kw: Any) -> dict[str, Any]:
        from unittest import mock

        from factonio.repos import countersign

        args = {"expected_head_sha": _HEAD, "why": "owner accepts the residual risk", "actor": "cli", **kw}
        with mock.patch.object(countersign, "repo_forge", forge or _FakeForge()):
            return countersign.countersign_change(_PR_REPO, _PR, **args)

    def _land(self, gh: Any = None, **kw: Any) -> dict[str, Any]:
        from unittest import mock

        from factonio.repos import land_change
        from tests.test_merge_method_and_ask_defaults import FakeGh

        with mock.patch("factonio.repos._run_gh", gh or FakeGh()):
            return land_change(_PR_REPO, _PR, expected_head_sha=_HEAD, workstream="t-m", **kw)

    @staticmethod
    def _rows(decision: str) -> list[dict[str, Any]]:
        from factonio import trail

        return [r for r in trail.query_decisions(limit=500) if r["decision"] == decision]

    def test_land_accepts_only_a_countersign_of_the_exact_failing_set(self):
        from factonio.repos.countersign import CountersignConflictError, CountersignForgeError

        _code, behavior = self._round()
        self.assertIn(f"Verify card {behavior} is done with verdict reject", self._land()["error"])
        conflicts = ({"verify_card_ids": [_code]}, {"verify_card_ids": [_code, behavior]}, {"panel_id": "vp_abc123"},
                     {"verify_card_ids": [behavior], "expected_head_sha": "b" * 40})
        for kw in conflicts:
            with self.subTest(kw=kw), self.assertRaises(CountersignConflictError) as ctx:
                self._countersign(**kw) if "verify_card_ids" in kw else self._countersign(verify_card_ids=[], **kw)
            self.assertEqual(ctx.exception.expected, {"verify_card_ids": [behavior], "panel_id": None})
        for forge in (_FakeForge(head="b" * 40), _FakeForge(state="closed")):
            with self.subTest(state=forge.state), self.assertRaises(CountersignConflictError):
                self._countersign(forge, verify_card_ids=[behavior])
        with self.assertRaises(CountersignForgeError):
            self._countersign(_FakeForge(error=True), verify_card_ids=[behavior])
        self.assertEqual(self._rows("countersign_rejection"), [])
        res = self._countersign(verify_card_ids=[behavior])
        row = res["countersign"]
        self.assertEqual((row["actor"], row["result"], row["workstream"], res["reconciled"]), ("cli", "countersigned",
                                                                                               "t-m", None))
        self.assertEqual(row["evidence"]["verdicts"], {behavior: "reject"})
        again = self._countersign(verify_card_ids=[behavior])
        self.assertEqual((again["already_countersigned"], again["countersign"]["id"]), (True, row["id"]))
        self.assertEqual(len(self._rows("countersign_rejection")), 1)
        landed = self._land()
        self.assertEqual((landed["merged"], landed["countersign_decision_id"]), (True, row["id"]), landed)
        ev = self._rows("land_change")[0]["evidence"]
        self.assertEqual((ev["countersigned"], ev["countersign_decision_id"], "reconciled" in ev), (True, row["id"], False))

    def test_a_countersign_never_covers_another_round_state_or_forge_gate(self):
        from unittest import mock

        from factonio.repos import countersign
        from tests._repo_fixtures import _complete
        from tests.test_merge_method_and_ask_defaults import FakeGh, _pr_node, _verify_card

        _code, behavior = self._round()
        row = self._countersign(verify_card_ids=[behavior])["countersign"]

        class RedCi(FakeGh):
            def __call__(self, args: list[str], **kw: Any) -> Any:
                if args[:2] == ["api", "graphql"]:
                    node = _pr_node()
                    node["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["state"] = "FAILURE"
                    node["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]["nodes"][0][
                        "conclusion"] = "FAILURE"
                    import subprocess
                    out = {"data": {"repository": {"pullRequest": node, "defaultBranchRef": {"name": "main"}}}}
                    return subprocess.CompletedProcess(["gh", *args], 0, json.dumps(out), "")
                return super().__call__(args, **kw)

        red = self._land(RedCi())
        self.assertEqual((red["merged"], red.get("check")), (False, None), red)
        self.assertIn("merge gate", red["error"].lower())
        with mock.patch.object(countersign, "find_countersigns", return_value=None), \
                mock.patch("factonio.repos.publish_verify.find_countersigns", return_value=None):
            self.assertIn("verdict reject", self._land()["error"], "an unreadable trail.db never accepts")
        pending = _verify_card("code")
        self.assertIn("Verification is pending", self._land()["error"])
        _complete(pending, "pass")
        retry = self._round(code="pass", behavior="reject")
        self.assertIn(f"Verify card {retry[1]} is done with verdict reject", self._land()["error"], "a later Retry")
        self.assertEqual({r["result"] for r in self._rows("land_change")}, {"refused"})
        self.assertFalse(self._rows("land_change")[0]["evidence"].get("countersigned"))
        self.assertEqual(self._countersign(verify_card_ids=[retry[1]])["countersign"]["evidence"]["verify_card_ids"],
                         [retry[1]])
        self.assertNotEqual(row["id"], self._land()["countersign_decision_id"])

    def test_missing_cards_unknown_verdicts_and_other_heads_are_never_countersignable(self):
        from factonio.repos.countersign import CountersignConflictError
        from tests._repo_fixtures import _complete
        from tests.test_merge_method_and_ask_defaults import _spawn_row, _verify_card

        code = _verify_card("code")
        _complete(code, "reject")
        no_verdict = _verify_card("behavior")
        _complete(no_verdict, None)
        for behavior in ("t_gone", no_verdict):  # a missing card, or a done card without an explicit verdict
            _spawn_row(verify_code_task_id=code, verify_behavior_task_id=behavior, head_sha=_HEAD)
            with self.subTest(behavior=behavior), self.assertRaises(CountersignConflictError) as ctx:
                self._countersign(verify_card_ids=[code])
            self.assertIn("Only a rejected or inconclusive verdict", str(ctx.exception))
            self.assertEqual(ctx.exception.expected, {"verify_card_ids": [], "panel_id": None})
        _code, behavior = self._round(head="b" * 40)
        with self.assertRaisesRegex(CountersignConflictError, "round ran at"):
            self._countersign(verify_card_ids=[behavior])
        self.assertEqual(self._rows("countersign_rejection"), [])

    def test_acceptance_is_exactly_coverage_of_the_failing_set_at_the_bound_head(self):
        from factonio import trail
        from factonio.repos.publish_merge import VerifyOutcome, countersign_acceptance
        from factonio.trail import countersign as cs

        heads = (_HEAD, "b" * 40)
        sets = ((["t_a"], None), (["t_a", "t_b"], None), (["t_b"], None), ([], "vp_1"), (["t_a"], "vp_1"))
        verdict = {"t_a": "reject", "t_b": "inconclusive"}
        for head in heads:
            for cards, panel in sets:
                ev = cs.build_countersign_evidence(**{**_CS_EVIDENCE, "change_id": _PR, "head_sha": head,
                                                      "verify_card_ids": cards, "panel_id": panel,
                                                      "verdicts": {c: verdict[c] for c in cards},
                                                      "panel_consensus": "reject" if panel else None})
                trail.log_decision(cs.COUNTERSIGN_DECISION, actor="cli", phase="merge", why="ok", evidence=ev,
                                   result="countersigned")
        rows = cs.find_countersigns(_PR_REPO, _PR) or []

        def accepted(outcome: VerifyOutcome, live: str, proven: bool = False) -> bool:
            def bind(head: Any) -> Any:
                return None if proven or head == live else "moved"
            return countersign_acceptance(outcome, full_repo=_PR_REPO, change_id=_PR, live_head=live, bind=bind) is not None

        for cards, panel in ((["t_a"], None), (["t_a", "t_b"], None), (["t_b"], None), ([], "vp_1"), (["t_c"], None),
                             (["t_a"], "vp_2")):
            for round_head in (None, _HEAD, "b" * 40):
                outcome = VerifyOutcome("rejected", verdicts={c: "reject" for c in cards}, panel_id=panel,
                                        round_head_sha=round_head)
                expect = any(cs.countersign_covers(r, repo=_PR_REPO, change_id=_PR, head_sha=_HEAD,
                                                   failing_card_ids=cards, panel_id=panel) for r in rows) \
                    and round_head in (None, _HEAD)
                with self.subTest(cards=cards, panel=panel, round_head=round_head):
                    self.assertEqual(accepted(outcome, _HEAD), expect)
                    self.assertFalse(accepted(outcome, "c" * 40), "a moved live head is never bound")
        for outcome in (VerifyOutcome(None, verdicts={"t_a": "reject"}), VerifyOutcome("pending"),
                        VerifyOutcome("unreadable")):
            with self.subTest(outcome=outcome):
                self.assertFalse(accepted(outcome, _HEAD))
        self.assertTrue(accepted(VerifyOutcome("rejected", verdicts={"t_a": "reject"}), "c" * 40, proven=True),
                        "a head proven rebase-equivalent (patch continuity) binds")

    def test_out_of_band_merge_is_reconciled_exactly_once(self):
        from factonio import trail

        _code, behavior = self._round()
        self._countersign(verify_card_ids=[behavior])
        merged = _FakeForge(state="merged")
        res = self._countersign(merged, verify_card_ids=[behavior])
        landing = self._rows("land_change")
        self.assertEqual(len(landing), 1)
        self.assertEqual(res["reconciled"], {"merged": True, "land_change_id": landing[0]["id"]})
        ev = landing[0]["evidence"]
        self.assertEqual((landing[0]["result"], ev["reconciled"], ev["countersigned"], ev["countersign_decision_id"],
                          ev["method"], ev["landed_sha"]),
                         ("merged", True, True, res["countersign"]["id"], None, None))
        again = self._countersign(merged, verify_card_ids=[behavior])
        self.assertEqual((again["already_countersigned"], again["reconciled"]["land_change_id"]),
                         (True, landing[0]["id"]))
        self.assertEqual((len(self._rows("land_change")), len(self._rows("countersign_rejection"))), (1, 1))
        self.assertEqual(trail.merged_prs_from_trail(["t-m"])["t-m"], [{"repo": _PR_REPO, "number": _PR, "ts": ANY}])
        self.assertEqual(merged.calls, 2)

    def test_idempotency_keys_replay_conflict_or_find_the_existing_countersign(self):
        from factonio.repos.countersign import CountersignConflictError

        _code, behavior = self._round()
        first = self._countersign(verify_card_ids=[behavior], idempotency_key="k-1", actor="human")
        replay = self._countersign(verify_card_ids=[behavior], idempotency_key="k-1", actor="human")
        self.assertEqual((replay["replayed"], replay["countersign"]["id"]), (True, first["countersign"]["id"]))
        with self.assertRaises(CountersignConflictError):
            self._countersign(verify_card_ids=[behavior], idempotency_key="k-1", actor="human", why="different")
        other = self._countersign(verify_card_ids=[behavior], idempotency_key="k-2", actor="human")
        self.assertTrue(other["already_countersigned"])
        self.assertEqual(len(self._rows("countersign_rejection")), 1)

    def _concurrently(self, forge: _FakeForge, keys: list[str], card: str) -> list[dict[str, Any]]:
        """``countersign_change`` once per key from parallel threads, all released together into the write and the
        reconciliation (the race windows of a check-then-write outside one transaction)."""
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from unittest import mock

        from factonio.repos import countersign

        def synced(original: Any) -> Any:
            barrier = Barrier(len(keys))

            def call(*a: Any, **kw: Any) -> Any:
                barrier.wait(timeout=30)
                return original(*a, **kw)
            return call

        with mock.patch.object(countersign, "repo_forge", forge), \
                mock.patch.object(countersign, "_write", synced(countersign._write)), \
                mock.patch.object(countersign, "_reconcile", synced(countersign._reconcile)), \
                ThreadPoolExecutor(max_workers=len(keys)) as pool:
            return list(pool.map(lambda key: countersign.countersign_change(
                _PR_REPO, _PR, expected_head_sha=_HEAD, verify_card_ids=[card], why="owner accepts the risk",
                actor="human", idempotency_key=key), keys))

    def test_concurrent_countersigns_write_one_countersign_and_one_reconciled_landing(self):
        for keys in (["k-same"] * 8, [f"k-{i}" for i in range(8)]):
            for state in ("open", "merged"):
                with self.subTest(distinct_keys=len(set(keys)), state=state):
                    self.setUp()
                    _code, behavior = self._round()
                    results = self._concurrently(_FakeForge(state=state), keys, behavior)
                    countersigns, landings = self._rows("countersign_rejection"), self._rows("land_change")
                    self.assertEqual(len(countersigns), 1, "exactly one active countersign")
                    self.assertEqual({r["countersign"]["id"] for r in results}, {countersigns[0]["id"]})
                    flag = "replayed" if len(set(keys)) == 1 else "already_countersigned"
                    self.assertEqual(sorted(bool(r.get(flag)) for r in results), [False] + [True] * 7)
                    self.assertEqual(len(landings), 1 if state == "merged" else 0, "at most one reconciled landing")
                    expected = {landings[0]["id"]} if landings else {None}
                    self.assertEqual({(r["reconciled"] or {}).get("land_change_id") for r in results}, expected)
                    replay = self._countersign(_FakeForge(state=state), verify_card_ids=[behavior],
                                               idempotency_key=keys[-1], actor="human", why="owner accepts the risk")
                    self.assertEqual((replay["replayed"], replay["countersign"]["id"]), (True, countersigns[0]["id"]),
                                     "a key bound to the existing countersign replays it")

    def test_same_key_replay_after_an_out_of_band_merge_reconciles_once(self):
        _code, behavior = self._round()
        first = self._countersign(verify_card_ids=[behavior], idempotency_key="k-1")
        merged = _FakeForge(state="merged")
        replays = [self._countersign(merged, verify_card_ids=[behavior], idempotency_key="k-1") for _ in range(2)]
        landing = self._rows("land_change")
        self.assertEqual([r["result"] for r in landing], ["merged"])
        for replay in replays:
            self.assertEqual((replay["replayed"], replay["countersign"]["id"], replay["reconciled"]),
                             (True, first["countersign"]["id"], {"merged": True, "land_change_id": landing[0]["id"]}))
        self.assertEqual(landing[0]["evidence"]["countersign_decision_id"], first["countersign"]["id"])

    def test_revoke_restores_the_refusal_and_is_owner_only(self):
        import os
        from unittest import mock

        from factonio.repos import countersign

        _code, behavior = self._round()
        row = self._countersign(verify_card_ids=[behavior])["countersign"]
        with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_worker"}), \
                mock.patch.object(countersign, "get_repo") as lookup:
            for call in (lambda: self._countersign(verify_card_ids=[behavior]),
                         lambda: countersign.revoke_countersign(_PR_REPO, _PR, row["id"], why="x", actor="cli")):
                with self.assertRaises(countersign.CountersignOwnerOnlyError):
                    call()
            lookup.assert_not_called()
        revoked = countersign.revoke_countersign(_PR_REPO, _PR, row["id"], why="risk no longer acceptable", actor="cli")
        self.assertEqual((revoked["revoked"]["result"], revoked["revoked"]["supersedes_id"]), ("revoked", row["id"]))
        for target in (row["id"], "d_unknown0000"):
            with self.subTest(target=target), self.assertRaises(countersign.CountersignConflictError):
                countersign.revoke_countersign(_PR_REPO, _PR, target, why="again", actor="cli")
        self.assertIn("verdict reject", self._land()["error"])
        fresh = self._countersign(verify_card_ids=[behavior])
        self.assertNotIn("already_countersigned", fresh)
        self.assertTrue(self._land()["merged"])
        with self.assertRaisesRegex(countersign.CountersignConflictError, "already landed"):
            countersign.revoke_countersign(_PR_REPO, _PR, fresh["countersign"]["id"], why="late", actor="cli")

    def test_a_revoked_key_replay_never_reconciles_a_merged_change(self):
        from factonio.repos import countersign

        _code, behavior = self._round()
        row = self._countersign(verify_card_ids=[behavior], idempotency_key="k-1")["countersign"]
        countersign.revoke_countersign(_PR_REPO, _PR, row["id"], why="risk no longer acceptable", actor="cli")
        with self.assertRaisesRegex(countersign.CountersignConflictError, "revoked") as ctx:
            self._countersign(_FakeForge(state="merged"), verify_card_ids=[behavior], idempotency_key="k-1")
        self.assertEqual(ctx.exception.expected, {"verify_card_ids": [behavior], "panel_id": None})
        self.assertEqual(self._rows("land_change"), [])
        fresh = self._countersign(_FakeForge(state="merged"), verify_card_ids=[behavior])
        self.assertEqual(self._rows("land_change")[0]["evidence"]["countersign_decision_id"], fresh["countersign"]["id"])

    def test_concurrent_distinct_key_revocations_write_one_revocation(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from unittest import mock

        from factonio.repos import countersign

        _code, behavior = self._round()
        row = self._countersign(verify_card_ids=[behavior])["countersign"]
        barrier, original = Barrier(4), countersign._write

        def synced(*a: Any, **kw: Any) -> Any:
            barrier.wait(timeout=30)
            return original(*a, **kw)

        def revoke(key: str) -> Any:
            try:
                return countersign.revoke_countersign(_PR_REPO, _PR, row["id"], why="revoke", actor="human",
                                                      idempotency_key=key)
            except countersign.CountersignConflictError as exc:
                return exc

        keys = [f"r-{i}" for i in range(4)]
        with mock.patch.object(countersign, "_write", synced), ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(revoke, keys))
        wins = [r for r in results if isinstance(r, dict)]
        self.assertEqual((len(wins), sum(isinstance(r, countersign.CountersignConflictError) for r in results)), (1, 3))
        revoked = [r for r in self._rows("countersign_rejection") if r["result"] == "revoked"]
        self.assertEqual([r["id"] for r in revoked], [wins[0]["revoked"]["id"]])
        replay = countersign.revoke_countersign(_PR_REPO, _PR, row["id"], why="revoke", actor="human",
                                                idempotency_key=keys[results.index(wins[0])])
        self.assertEqual((replay["replayed"], replay["revoked"]["id"]), (True, wins[0]["revoked"]["id"]))

    def _interleaved(self, first: str) -> None:
        """Start a revoke (``first="reconcile"``) or a merged-Change reconciliation (``first="revoke"``) and let the
        other operation commit after it validated, right before its own write transaction."""
        from unittest import mock

        from factonio.repos import countersign

        _code, behavior = self._round()
        row = self._countersign(verify_card_ids=[behavior])["countersign"]
        hooked = "_write" if first == "reconcile" else "_reconcile"
        original = getattr(countersign, hooked)

        def reconcile() -> Any:
            return self._countersign(_FakeForge(state="merged"), verify_card_ids=[behavior])

        def revoke() -> Any:
            return countersign.revoke_countersign(_PR_REPO, _PR, row["id"], why="revoke", actor="cli")

        def interleave(*a: Any, **kw: Any) -> Any:
            with mock.patch.object(countersign, hooked, original):
                reconcile() if first == "reconcile" else revoke()
            return original(*a, **kw)

        with mock.patch.object(countersign, hooked, interleave), self.assertRaises(countersign.CountersignConflictError):
            revoke() if first == "reconcile" else reconcile()
        revoked = [r for r in self._rows("countersign_rejection") if r["result"] == "revoked"]
        landings = self._rows("land_change")
        self.assertEqual((len(revoked), len(landings)), (0, 1) if first == "reconcile" else (1, 0))
        self.assertEqual([r["evidence"]["countersign_decision_id"] for r in landings], [row["id"]] * len(landings))

    def test_revoke_and_reconciliation_serialize_in_either_order(self):
        for first in ("reconcile", "revoke"):
            with self.subTest(first=first):
                self.setUp()
                self._interleaved(first)

    @staticmethod
    def _receipt_row(*, failing: bool = False, workstream: str = "t-m", repo_slug: str = "acme-sample",
                     extra: Any = None, **over: Any) -> dict[str, Any]:
        """One logged ``mechanical_verify`` receipt for PR #21 at ``_HEAD`` (``failing``: its required hooks failed)."""
        from factonio import trail
        from tests._mechanical_verify import MECHANICAL_CHECKS, _receipt

        checks = {**MECHANICAL_CHECKS, "status": "fail", "ok": False, "hooks_ok": False} if failing else MECHANICAL_CHECKS
        receipt = {**_receipt(**{"pr_number": _PR, "mechanical_checks": checks, "scenarios": [], **over}), **(extra or {})}
        return trail.log_decision("mechanical_verify", workstream=workstream, repo_slug=repo_slug, phase="verify",
                                  why="Mechanical Verification", evidence=receipt, result=str(receipt["status"]))

    def test_a_failed_latest_mechanical_verification_overrides_an_earlier_countersign(self):
        from unittest import mock

        from factonio import trail
        from factonio.repos.countersign import CountersignConflictError

        variants = {
            "failed rerun": lambda: self._receipt_row(failing=True),
            "other workstream": lambda: self._receipt_row(failing=True, workstream="t-other"),
            "other unit": lambda: self._receipt_row(failing=True, extra={"unit": "u-1"}),
            "mismatched base": lambda: self._receipt_row(base_branch="release"),
            "malformed": lambda: self._receipt_row(extra={"schema_version": 99}),
            "superseded": lambda: trail.log_decision("note", why="retracted", supersedes_id=self._receipt_row()["id"]),
        }
        for name, fail in variants.items():
            with self.subTest(variant=name):
                self.setUp()
                _code, behavior = self._round()
                self._receipt_row()
                row = self._countersign(verify_card_ids=[behavior])["countersign"]
                fail()
                refused = self._land()
                self.assertEqual((refused["merged"], refused.get("countersign_decision_id")), (False, None), refused)
                self.assertIn("never covers a Mechanical Verification failure", refused["error"])
                with self.assertRaisesRegex(CountersignConflictError, "Mechanical Verification") as ctx:
                    self._countersign(verify_card_ids=[behavior], idempotency_key="k-after")
                self.assertEqual(ctx.exception.expected, {"verify_card_ids": [], "panel_id": None})
                self.assertEqual([r["id"] for r in self._rows("countersign_rejection")], [row["id"]])
                self.assertEqual({r["result"] for r in self._rows("land_change")}, {"refused"})
        self.setUp()
        _code, behavior = self._round()
        row = self._countersign(verify_card_ids=[behavior])["countersign"]
        with mock.patch("factonio.repos.publish_verify.latest_mechanical_verify_receipts", return_value=None):
            self.assertIn("could not be read", self._land()["error"], "unreadable receipts fail closed")
        self._receipt_row(failing=True)
        self._receipt_row(base_branch="release", pr_number=_PR + 1)  # another Change's receipt never decides
        self.assertFalse(self._land()["merged"])
        self._receipt_row()
        landed = self._land()
        self.assertEqual((landed["merged"], landed["countersign_decision_id"]), (True, row["id"]),
                         "a newer passing rerun at that head restores the countersign")

    def _refused_both_ways(self, marker: str) -> None:
        """Landing and a fresh countersign both refuse (an earlier countersign, if any, never lands)."""
        from factonio.repos.countersign import CountersignConflictError

        refused = self._land()
        self.assertEqual((refused["merged"], refused.get("countersign_decision_id")), (False, None), refused)
        self.assertIn(marker, refused["error"])
        with self.assertRaisesRegex(CountersignConflictError, marker) as ctx:
            self._countersign(verify_card_ids=self.cards, idempotency_key="k-fresh")
        self.assertEqual(ctx.exception.expected["verify_card_ids"], [])

    def test_a_numbered_mechanical_only_round_needs_a_passing_replacement_mechanical_checks_receipt(self):
        from tests._repo_fixtures import _complete
        from tests.test_merge_method_and_ask_defaults import _spawn_row, _verify_card

        passing = {"ran": True, "ok": True, "hooks_ok": True}
        refusing: dict[str, dict[str, Any]] = {
            "missing": {},
            "failed": {"mechanical_checks_receipt": {**passing, "ok": False, "hooks_ok": False}},
            "malformed": {"mechanical_checks_receipt": "passed"},
            "null canonical masks a passing legacy": {"mechanical_checks_receipt": None, "layer_a_receipt": passing},
            "failed legacy": {"layer_a_receipt": {**passing, "hooks_ok": False}},
            "Behavior Check named": {"mechanical_checks_receipt": passing, "blackbox_card_id": "t_vb"},
        }
        for name, receipt in refusing.items():
            with self.subTest(receipt=name):
                self.setUp()
                code = _verify_card("code")
                _complete(code, "reject")
                self.cards = [code]
                _spawn_row(blackbox_mode="mechanical_only", verify_code_task_id=code, head_sha=_HEAD, **receipt)
                self._refused_both_ways("Mechanical Checks receipt")
                self.assertEqual(self._rows("countersign_rejection"), [])
        for key in ("mechanical_checks_receipt", "layer_a_receipt"):
            with self.subTest(control=key):
                self.setUp()
                code = _verify_card("code")
                _complete(code, "reject")
                evidence: dict[str, Any] = {key: passing}
                _spawn_row(blackbox_mode="mechanical_only", verify_code_task_id=code, head_sha=_HEAD, **evidence)
                row = self._countersign(verify_card_ids=[code])["countersign"]
                self.assertEqual(row["evidence"]["verdicts"], {code: "reject"})
                if key == "layer_a_receipt":  # a newer round of the same card with a failed receipt: prior countersign
                    _spawn_row(blackbox_mode="mechanical_only", verify_code_task_id=code, head_sha=_HEAD,
                               mechanical_checks_receipt={**passing, "ok": False})
                    self.cards = [code]
                    self._refused_both_ways("Mechanical Checks receipt")
                    continue
                landed = self._land()
                self.assertEqual((landed["merged"], landed["countersign_decision_id"]), (True, row["id"]), landed)

    @staticmethod
    def _corrupt(decision_id: str, evidence_json: Any = "{not json") -> None:
        import sqlite3
        from contextlib import closing

        from factonio.trail.store import resolve_db_path

        # Simulates on-disk corruption: the append-only guard is lifted only around the fixture rewrite.
        with closing(sqlite3.connect(resolve_db_path(None))) as conn, conn:
            guards = conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'decisions'"
                                  ).fetchall()
            for name, _ in guards:
                conn.execute(f'DROP TRIGGER "{name}"')
            conn.execute("UPDATE decisions SET evidence_json = ? WHERE id = ?", (evidence_json, decision_id))
            for _, sql in guards:
                conn.execute(sql)

    def test_an_unreadable_or_unusable_referenced_mechanical_verify_receipt_fails_closed(self):
        from factonio import trail
        from tests._repo_fixtures import _complete
        from tests.test_merge_method_and_ask_defaults import _spawn_row, _verify_card

        def round_on_round(receipt: str) -> None:
            ids = _verify_card("code"), _verify_card("behavior")
            _complete(ids[0], "pass")
            _complete(ids[1], "reject")
            self.cards = [ids[1]]
            _spawn_row(verify_code_task_id=ids[0], verify_behavior_task_id=ids[1], head_sha=_HEAD,
                       mechanical_verify_decision_id=receipt)

        def round_on_card(receipt: str) -> None:
            ids = _verify_card("code"), _verify_card("behavior")
            _complete(ids[0], "pass", mechanical_verify_receipt=receipt)
            _complete(ids[1], "reject")
            self.cards = [ids[1]]
            _spawn_row(verify_code_task_id=ids[0], verify_behavior_task_id=ids[1], head_sha=_HEAD)

        def other_head() -> str:
            return str(self._receipt_row(head_sha="b" * 40)["id"])

        faults: dict[str, Any] = {
            "invalid JSON": lambda rid: self._corrupt(rid),
            "non-object JSON": lambda rid: self._corrupt(rid, "[1, 2]"),
            "empty evidence": lambda rid: self._corrupt(rid, ""),
            "superseded": lambda rid: trail.log_decision("note", why="retracted", supersedes_id=rid),
        }
        for seed in (round_on_round, round_on_card):
            for name, fault in faults.items():
                for prior in (False, True):
                    with self.subTest(reference=seed.__name__, fault=name, prior_countersign=prior):
                        self.setUp()
                        rid = str(self._receipt_row()["id"])
                        seed(rid)
                        if prior:
                            self._countersign(verify_card_ids=self.cards)
                        fault(rid)
                        self._refused_both_ways("Mechanical Verification")
                        self.assertEqual({r["result"] for r in self._rows("land_change")}, {"refused"})
        for name, ref in (("missing", lambda: "d_missing"), ("another head", other_head)):
            with self.subTest(reference=name):
                self.setUp()
                round_on_round(ref())
                self._refused_both_ways("Mechanical Verification")
        with self.subTest(unreferenced="corrupt receipt of the workstream"):
            self.setUp()
            round_on_round(str(self._receipt_row()["id"]))
            self._countersign(verify_card_ids=self.cards)
            self._corrupt(str(self._receipt_row(workstream="t-m", pr_number=_PR + 1)["id"]))
            self._refused_both_ways("unreadable evidence")
        with self.subTest(control="referenced passing receipt"):
            self.setUp()
            round_on_card(str(self._receipt_row()["id"]))
            row = self._countersign(verify_card_ids=self.cards)["countersign"]
            landed = self._land()
            self.assertEqual((landed["merged"], landed["countersign_decision_id"]), (True, row["id"]), landed)

    def test_a_rejecting_panel_is_countersigned_by_its_panel_id(self):
        from factonio.repos.countersign import CountersignConflictError
        from tests._repo_fixtures import _complete
        from tests.test_merge_method_and_ask_defaults import _spawn_row, _verify_card

        lanes = []
        for vendor, verdict in (("openai", "reject"), ("google", "pass")):
            stamp = f"- Verification panel: `vp_rej001` (rigor=`high`, vendor=`{vendor}`, model=`m`)\n"
            lane = {"vendor": vendor, "verify_code_task_id": _verify_card("code", panel=stamp),
                    "verify_behavior_task_id": _verify_card("behavior", panel=stamp)}
            _complete(lane["verify_code_task_id"], verdict)
            _complete(lane["verify_behavior_task_id"], "pass")
            lanes.append(lane)
        _spawn_row(panel_id="vp_rej001", panel_lanes=lanes, head_sha=_HEAD)
        with self.assertRaises(CountersignConflictError) as ctx:
            self._countersign(verify_card_ids=[lanes[0]["verify_code_task_id"]])
        self.assertEqual(ctx.exception.expected, {"verify_card_ids": [], "panel_id": "vp_rej001"})
        row = self._countersign(panel_id="vp_rej001")["countersign"]
        self.assertEqual((row["evidence"]["panel_consensus"], row["card_id"]), ("reject", ""))
        self.assertTrue(self._land()["merged"])


class TestLocalBranchCountersign(unittest.TestCase):
    def setUp(self) -> None:
        import contextlib

        from factonio.repos import add_repo
        from tests._repo_fixtures import _commit, _git, _git_env
        from tests.test_local_and_ghes_repos import _local_git

        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        home = stack.enter_context(isolated_hermes_home(stores=True))
        stack.enter_context(_no_worker_env())
        self.repo = _local_git(home, branch="main")
        with _git_env():
            _git(self.repo, "checkout", "-q", "-b", "feat/x")
            self.sha = _commit(self.repo, {"x.txt": "x\n"}, "feat")
            _git(self.repo, "checkout", "-q", "main")
        add_repo("local/app", local_path=str(self.repo))

    def _land(self) -> dict[str, Any]:
        from factonio.repos import land_change
        from tests._repo_fixtures import _git_env

        with _git_env():
            return land_change("local-app", "feat/x", expected_head_sha=self.sha, delete_branch=False)

    def _countersign(self, cards: list[str], **kw: Any) -> dict[str, Any]:
        from factonio.repos.countersign import countersign_change

        return countersign_change("local-app", "feat/x", verify_card_ids=cards, expected_head_sha=self.sha,
                                  why="owner accepts", actor="cli", **kw)

    def _main(self) -> str:
        from tests._repo_fixtures import _git

        return _git(self.repo, "rev-parse", "main").strip()

    def _receipt_row(self, *, failing: bool = False) -> None:
        from tests._mechanical_verify import _ci

        TestCountersignLandFlow._receipt_row(
            failing=failing, workstream="t-pub", repo_slug="local-app", target_mode="local", pr_number=None,
            branch="feat/x", repo="local/app", head_sha=self.sha, base_ref="refs/heads/main", ci_gate=_ci(mode="local"))

    def test_a_rejected_local_branch_lands_once_countersigned_at_its_exact_head(self):
        from factonio.repos.countersign import CountersignConflictError
        from tests._repo_fixtures import seed_local_verification

        cards = sorted(seed_local_verification("local/app", "feat/x", self.sha, "main", verdict="reject"))
        self.assertIn("Not locally verified", self._land()["error"])
        with self.assertRaises(CountersignConflictError) as ctx:
            self._countersign(cards[:1])
        self.assertEqual(ctx.exception.expected, {"verify_card_ids": cards, "panel_id": None})
        row = self._countersign(cards)["countersign"]
        self.assertEqual((row["evidence"]["change_id"], row["evidence"]["live_state"], row["workstream"]),
                         ("feat/x", "open", "t-pub"))
        landed = self._land()
        self.assertEqual((landed["merged"], landed["workstream"], landed["countersign_decision_id"]),
                         (True, "t-pub", row["id"]), landed)
        again = self._countersign(cards)
        self.assertEqual((again["already_countersigned"], again["reconciled"]), (True, None))

    def test_a_failed_latest_local_mechanical_verification_overrides_an_earlier_countersign(self):
        from factonio.repos.countersign import CountersignConflictError
        from tests._repo_fixtures import seed_local_verification

        cards = sorted(seed_local_verification("local/app", "feat/x", self.sha, "main", verdict="reject"))
        self._receipt_row()
        row = self._countersign(cards)["countersign"]
        self._receipt_row(failing=True)
        main = self._main()
        refused = self._land()
        self.assertEqual((refused["merged"], refused.get("countersign_decision_id")), (False, None), refused)
        self.assertIn("never covers a Mechanical Verification failure", refused["error"])
        self.assertEqual(self._main(), main, "the base branch never moves")
        with self.assertRaisesRegex(CountersignConflictError, "Mechanical Verification"):
            self._countersign(cards, idempotency_key="k-after")
        self._receipt_row()
        landed = self._land()
        self.assertEqual((landed["countersign_decision_id"], self._main()), (row["id"], landed["landed_sha"]), landed)

    def _code_card(self) -> str:
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing

        from tests._repo_fixtures import _complete

        body = f"- Repository: `local/app`\n- Local branch target: `feat/x` (base=`main`, head=`{self.sha}`)\n"
        with connect_closing() as conn:
            card = kb.create_task(conn, title="[verify:code] local/app@feat/x", body=body, assignee="factonio",
                                  tenant="t-pub", skills=["factonio:verify-code"])
        _complete(card, "reject")
        return card

    def _mechanical_only_row(self, code: str, receipt: Any, **target: Any) -> None:
        from factonio import trail

        evidence = {"blackbox_mode": "mechanical_only", "verify_code_task_id": code, "branch": "feat/x",
                    "base_branch": "main", "head_sha": self.sha, "mechanical_checks_receipt": receipt, **target}
        trail.log_decision("spawn_verify", workstream="t-pub", repo_slug="local-app", phase="verify", why="spawned",
                           evidence=evidence, result="spawned")

    def test_a_rejected_mechanical_only_round_is_countersignable_only_with_passing_mechanical_checks(self):
        from factonio.repos.countersign import CountersignConflictError

        code = self._code_card()
        passing = {"ran": True, "ok": True, "hooks_ok": True}
        refusing = {
            "missing": None,
            "failed": lambda: self._mechanical_only_row(code, {**passing, "ok": False, "hooks_ok": False}),
            "mismatched base": lambda: self._mechanical_only_row(code, passing, base_branch="release"),
            "mismatched head": lambda: self._mechanical_only_row(code, passing, head_sha="b" * 40),
            "Behavior Check named": lambda: self._mechanical_only_row(code, passing, behavior_card_id="t_vb"),
        }
        for name, seed in refusing.items():
            with self.subTest(receipt=name):
                if seed is not None:
                    seed()
                with self.assertRaisesRegex(CountersignConflictError, "Only a rejected or inconclusive") as ctx:
                    self._countersign([code])
                self.assertEqual(ctx.exception.expected, {"verify_card_ids": [], "panel_id": None})
                self.assertIn("Not locally verified", self._land()["error"])
        self._mechanical_only_row(code, passing)
        row = self._countersign([code])["countersign"]
        self.assertEqual((row["evidence"]["verify_card_ids"], row["evidence"]["verdicts"]), ([code], {code: "reject"}))
        landed = self._land()
        self.assertEqual((landed["merged"], landed["countersign_decision_id"], self._main()),
                         (True, row["id"], landed["landed_sha"]), landed)


_REV, _BRIEF = "c" * 64, "d" * 64
_SP_EVIDENCE: dict[str, Any] = {"repo": "acme/sample", "forge": "github", "change_id": 21, "base_branch": "main", "head_sha": _HEAD,
                "policy_revision": _REV, "round_id": "d_round1",
                "reviewers": [{"id": "sdk", "card_id": "t_sdk", "verdict": "reject", "brief_sha256": _BRIEF}]}


def _sp_row(fields: Any = None, **row: Any) -> dict[str, Any]:
    from factonio.trail import countersign as cs

    ev = cs.build_specialist_countersign_evidence(**(fields or _SP_EVIDENCE))
    return {"id": "d_cs", "decision": cs.SPECIALIST_COUNTERSIGN_DECISION, "result": "countersigned",
            "is_superseded": False, "actor": "cli", "evidence": ev, **row}


class TestSpecialistCountersignCore(unittest.TestCase):
    """`trail.countersign`: the strict ``countersign_specialist`` evidence and its exact-tuple coverage."""

    def test_build_evidence_is_strict_typed_and_sorted(self):
        from factonio.trail import countersign as cs

        two = [{"id": "sdk", "card_id": "t_b", "verdict": "inconclusive", "brief_sha256": _BRIEF},
               {"id": "api", "card_id": "t_a", "verdict": "reject", "brief_sha256": _BRIEF}]
        ev = cs.build_specialist_countersign_evidence(**{**_SP_EVIDENCE, "head_sha": "A" * 40, "reviewers": two})
        self.assertEqual((ev["schema_version"], ev["head_sha"], [r["id"] for r in ev["reviewers"]]),
                         (1, _HEAD, ["api", "sdk"]))
        branch = cs.build_specialist_countersign_evidence(**{**_SP_EVIDENCE, "change_id": "feat/x"})
        self.assertEqual(branch["change_id"], "feat/x")  # a branch stays a branch on a numbered forge
        reviewer = _SP_EVIDENCE["reviewers"][0]
        bad = [{"forge": "bitbucket"}, {"change_id": True}, {"change_id": 0}, {"change_id": "HEAD"},
               {"forge": "local", "change_id": 21}, {"base_branch": None}, {"base_branch": " main"},
               {"head_sha": "a" * 12}, {"policy_revision": None}, {"policy_revision": "C" * 64},
               {"round_id": "a b"}, {"reviewers": []}, {"reviewers": reviewer},
               {"reviewers": [reviewer, reviewer]}, {"reviewers": [{**reviewer, "verdict": "pass"}]},
               {"reviewers": [{**reviewer, "id": "s d k"}]}, {"reviewers": [{**reviewer, "brief_sha256": "x"}]},
               {"reviewers": [{**reviewer, "extra": 1}]}, {"reviewers": [{**reviewer, "card_id": "t\x00"}]},
               {"reviewers": [{**reviewer, "id": f"r{i}"} for i in range(21)]}]
        for change in bad:
            with self.subTest(change=change), self.assertRaises(ValueError):
                cs.build_specialist_countersign_evidence(**{**_SP_EVIDENCE, **change})

    def test_covers_only_an_active_owner_row_of_the_exact_tuple(self):
        from factonio.trail import countersign as cs

        expected = cs.build_specialist_countersign_evidence(**_SP_EVIDENCE)
        self.assertTrue(cs.specialist_countersign_covers(_sp_row(), expected))
        self.assertTrue(cs.specialist_countersign_covers(_sp_row({**_SP_EVIDENCE, "repo": "ACME/Sample"}), expected))
        for row in ({"is_superseded": True}, {"result": "revoked"}, {"actor": "worker"}, {"actor": "agent"},
                    {"decision": cs.COUNTERSIGN_DECISION}, {"evidence": {**expected, "schema_version": 2}},
                    {"evidence": {**expected, "schema_version": True}}, {"evidence": {**expected, "extra": 1}},
                    {"evidence": None}):
            with self.subTest(row=row):
                self.assertFalse(cs.specialist_countersign_covers(_sp_row(**row), expected))
        builtin = {**_sp_row(), "decision": cs.COUNTERSIGN_DECISION}
        self.assertFalse(cs.countersign_covers(builtin, repo="acme/sample", change_id=21, head_sha=_HEAD,
                                               failing_card_ids=["t_sdk"], panel_id=None))
        self.assertFalse(cs.countersign_covers(_sp_row(), repo="acme/sample", change_id=21, head_sha=_HEAD,
                                               failing_card_ids=["t_sdk"], panel_id=None))
        self.assertIsNone(cs.covering_specialist_countersign_id([_sp_row({**_SP_EVIDENCE, "change_id": "feat/x"})],
                                                                 expected))
        self.assertEqual(cs.covering_specialist_countersign_id([_sp_row()], expected), "d_cs")


class _SpecialistFixture(unittest.TestCase):
    """A registered ``acme/sample`` with one required (``sdk``) and one advisory (``maint``) reviewer."""

    def setUp(self) -> None:
        from tests import test_merge_method_and_ask_defaults as ask_suite
        from tests._repo_fixtures import _set_repo_field
        from tests.test_land_gate_wiring import POLICY

        ask_suite.TestMergePrMethod.setUp(self)  # type: ignore[arg-type]  # shared fixture setUp
        _set_repo_field("acme-sample", specialist_reviewers=POLICY)

    @staticmethod
    def _rejected(**kw: Any) -> tuple[dict[str, str], str]:
        from factonio import trail
        from tests.test_land_gate_wiring import POLICY, _finish, _round

        cards = _round(POLICY, **kw)
        _finish(cards["sdk"], "reject", "sdk", kw.get("head", _HEAD), findings=["removed Client.close"])
        return cards, str(trail.query_decisions(limit=1)[0]["id"])

    @staticmethod
    def _sign(forge: Any = None, change: Any = _PR, **kw: Any) -> dict[str, Any]:
        from unittest import mock

        from factonio.repos import countersign
        from tests.test_land_gate_wiring import POLICY, _revision

        args = {"expected_head_sha": _HEAD, "specialist_reviewer_ids": ["sdk"], "policy_revision": _revision(POLICY),
                "why": "intentional SDK break", "actor": "cli", **kw}
        with mock.patch.object(countersign, "repo_forge", forge or _FakeForge()):
            return countersign.countersign_specialists(_PR_REPO, change, **args)


class TestSpecialistCountersignFlow(_SpecialistFixture):
    """Owner ``countersign_specialist`` (`repos.countersign.countersign_specialists`) and its use by the one gate."""

    def test_only_the_exact_completed_failing_set_is_countersigned(self):
        from factonio.repos.countersign import CountersignConflictError
        from tests.test_land_gate_wiring import POLICY, _finish, _review, _revision, _round

        cards = _round(POLICY)
        with self.assertRaisesRegex(CountersignConflictError, "Only completed") as ctx:
            self._sign()  # the required reviewer is still pending
        self.assertEqual(ctx.exception.expected["specialist_reviewer_ids"], [])
        _finish(cards["sdk"], "reject", "sdk")
        conflicts = ({"specialist_reviewer_ids": ["maint"]}, {"specialist_reviewer_ids": ["sdk", "maint"]},
                     {"policy_revision": "e" * 64}, {"expected_head_sha": "b" * 40}, {"base_branch": "release"})
        for kw in conflicts:
            with self.subTest(kw=kw), self.assertRaises(CountersignConflictError) as ctx:
                self._sign(**kw)
            self.assertEqual({k: ctx.exception.expected[k] for k in ("specialist_reviewer_ids", "policy_revision")},
                             {"specialist_reviewer_ids": ["sdk"], "policy_revision": _revision(POLICY)})
        for forge in (_FakeForge(state="merged"), _FakeForge(state="closed"), _FakeForge(head="b" * 40)):
            with self.subTest(state=forge.state), self.assertRaises(CountersignConflictError):
                self._sign(forge)
        for kw in ({"specialist_reviewer_ids": []}, {"specialist_reviewer_ids": ["sdk", "sdk"]},
                   {"specialist_reviewer_ids": "sdk"}, {"policy_revision": None}, {"why": " "}, {"actor": "agent"}):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                self._sign(**kw)
        self.assertEqual(_review({"pr_number": _PR})["state"], "blocked")
        self.assertEqual(TestCountersignLandFlow._rows("countersign_specialist"), [])
        row = self._sign()["countersign"]
        ev = row["evidence"]
        self.assertEqual((row["actor"], row["result"], ev["change_id"], ev["base_branch"], ev["policy_revision"]),
                         ("cli", "countersigned", _PR, "main", _revision(POLICY)))
        self.assertEqual(ev["reviewers"], [{"id": "sdk", "card_id": cards["sdk"], "verdict": "reject",
                                            "brief_sha256": _review({"pr_number": _PR})["reviewers"][0]["brief_sha256"]}])
        review = _review({"pr_number": _PR})
        self.assertEqual((review["state"], review["countersign_id"]), ("countersigned", row["id"]))
        self.assertEqual(self._sign()["already_countersigned"], True)
        self.assertEqual(len(TestCountersignLandFlow._rows("countersign_specialist")), 1)

    def test_a_countersign_covers_nothing_else(self):
        from factonio import trail
        from tests.test_land_gate_wiring import POLICY, _finish, _review, _round

        _cards, _rid = self._rejected()
        signed = self._sign()["countersign"]
        self.assertEqual(_review({"pr_number": _PR})["state"], "countersigned")
        for target, head, base in (({"pr_number": _PR}, "b" * 40, "main"), ({"pr_number": _PR}, _HEAD, "release"),
                                   ({"pr_number": 22}, _HEAD, "main")):
            self.assertEqual(_review(target, head=head, base=base)["state"], "blocked", (target, head, base))
        self.assertIsNone(_review({"pr_number": _PR}, head="b" * 40)["countersign_id"])
        fresh = _round(POLICY)  # a fresh Verify round: same failing reviewer, a new round and Card
        _finish(fresh["sdk"], "reject", "sdk")
        self.assertEqual(_review({"pr_number": _PR})["state"], "blocked")
        trail.log_decision("countersign_rejection", workstream="t-sp", repo_slug="acme-sample", phase="merge",
                           actor="cli", why="built-in", result="countersigned",
                           evidence={"repo": "acme/sample", "forge": "github", "change_id": _PR, "head_sha": _HEAD,
                                     "verify_card_ids": [fresh["sdk"]], "panel_id": None})
        self.assertEqual(_review({"pr_number": _PR})["state"], "blocked")  # a built-in countersign never covers
        self.assertNotEqual(self._sign()["countersign"]["id"], signed["id"])
        self.assertEqual(_review({"pr_number": _PR})["state"], "countersigned")

    def test_a_branch_countersign_never_transfers_to_the_published_change(self):
        from factonio import trail
        from tests.test_land_gate_wiring import _review

        self._rejected(pr=None, branch="feat/a")
        trail.log_decision("publish_change", repo_slug="acme-sample", phase="publish", why="link", result="published",
                           evidence={"branch": "feat/a", "change_id": _PR, "head_sha": _HEAD, "base_branch": "main"})
        self.assertEqual(_review({"pr_number": _PR})["countersignable"], True)  # the linked local-first round
        with mock_branch(_HEAD):
            row = self._sign(change="feat/a")["countersign"]
        self.assertEqual(row["evidence"]["change_id"], "feat/a")
        self.assertEqual(_review({"branch": "feat/a"})["state"], "countersigned")
        self.assertEqual(_review({"pr_number": _PR})["state"], "blocked")
        self.assertEqual(self._sign()["countersign"]["evidence"]["change_id"], _PR)  # landing needs its own
        self.assertEqual(_review({"pr_number": _PR})["state"], "countersigned")

    def test_owner_only_before_any_read(self):
        import os
        from unittest import mock

        from factonio.repos import countersign

        with mock.patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_worker"}), \
                mock.patch.object(countersign, "get_repo") as lookup, \
                mock.patch.object(countersign, "specialist_review") as review:
            for call in (self._sign, lambda: countersign.revoke_countersign(_PR_REPO, _PR, "d_x", why="x",
                                                                           actor="cli")):
                with self.assertRaises(countersign.CountersignOwnerOnlyError):
                    call()
            lookup.assert_not_called()
            review.assert_not_called()

    def test_land_uses_and_records_the_countersign_which_then_cannot_be_revoked(self):
        from unittest import mock

        from factonio.repos import countersign, merge_pr
        from tests._repo_fixtures import _complete
        from tests.test_merge_method_and_ask_defaults import FakeGh, _merge_rows, _verify_card
        from tests.test_land_gate_wiring import _review

        code, behavior = _verify_card("code"), _verify_card("behavior")
        _complete(code, "pass")
        _complete(behavior, "pass")
        self._rejected(verify_code_task_id=code, verify_behavior_task_id=behavior)
        with mock.patch("factonio.repos._run_gh", FakeGh()):
            refused = merge_pr(_PR_REPO, _PR, expected_head_sha=_HEAD)
        self.assertEqual((refused["merged"], refused["check"]), (False, "specialist_review"), refused)
        row = self._sign()["countersign"]
        revoked = countersign.revoke_countersign(_PR_REPO, _PR, row["id"], why="not acceptable", actor="cli")
        self.assertEqual((revoked["revoked"]["result"], revoked["revoked"]["supersedes_id"]), ("revoked", row["id"]))
        self.assertEqual(_review({"pr_number": _PR})["state"], "blocked")
        with self.assertRaises(countersign.CountersignConflictError):
            countersign.revoke_countersign(_PR_REPO, _PR, row["id"], why="again", actor="cli")
        row = self._sign()["countersign"]
        with mock.patch("factonio.repos._run_gh", FakeGh()):
            landed = merge_pr(_PR_REPO, _PR, expected_head_sha=_HEAD)
        self.assertTrue(landed["merged"], landed)
        evidence = _merge_rows()[-1]["evidence"]
        self.assertEqual((evidence["specialist_review"]["state"], evidence["specialist_countersign_decision_id"]),
                         ("countersigned", row["id"]))
        self.assertNotIn("countersign_decision_id", evidence)  # never a built-in countersign
        with self.assertRaisesRegex(countersign.CountersignConflictError, "already used"):
            countersign.revoke_countersign(_PR_REPO, _PR, row["id"], why="late", actor="cli")

    def test_an_unpublished_branch_is_read_from_the_checkout_and_must_be_unlanded(self):
        from factonio.repos.countersign import CountersignConflictError, CountersignForgeError
        from tests._repo_fixtures import _commit, _git, _git_env, _set_repo_field
        from tests.test_land_gate_wiring import _review
        from tests.test_local_and_ghes_repos import _local_git

        with self.assertRaises(CountersignForgeError):  # no registered checkout to read the branch from
            self._sign(change="feat/a")
        repo = _local_git(self.home, name="sample-git", branch="main")  # type: ignore[attr-defined]
        with _git_env():
            _git(repo, "checkout", "-q", "-b", "feat/a")
            sha = _commit(repo, {"sdk.py": "def close(): ...\n"}, "drop close")
            _git(repo, "checkout", "-q", "main")
            _git(repo, "branch", "release")
        _set_repo_field("acme-sample", path=str(repo))
        self._rejected(pr=None, branch="feat/a", head=sha)
        with self.assertRaisesRegex(CountersignConflictError, "stale"):  # the round judged another base
            self._sign(change="feat/a", expected_head_sha=sha, base_branch="release")
        row = self._sign(change="feat/a", expected_head_sha=sha)["countersign"]
        self.assertEqual((row["evidence"]["change_id"], row["evidence"]["forge"]), ("feat/a", "github"))
        self.assertEqual(_review({"branch": "feat/a"}, head=sha)["state"], "countersigned")
        with _git_env():
            _git(repo, "merge", "-q", "--ff-only", "feat/a")
        with self.assertRaisesRegex(CountersignConflictError, "unlanded branch"):
            self._sign(change="feat/a", expected_head_sha=sha)


class TestSpecialistCountersignCli(_SpecialistFixture):
    """`hermes factonio countersign --specialist`: preflight, owner-only refusal, record, conflict and revoke."""

    def _cli(self, *argv: str, env: Any = None) -> tuple[int, dict[str, Any]]:
        import argparse
        import contextlib
        import io
        import os
        from unittest import mock

        from factonio.entrypoints.commands import handle_cli, setup_parser
        from factonio.repos import countersign
        from tests._env import PLUGIN_ROOT

        parser = argparse.ArgumentParser(prog="hermes factonio")
        setup_parser(parser)
        out, code = io.StringIO(), 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(countersign, "repo_forge", _FakeForge()), mock.patch.dict(os.environ, env or {}):
            try:
                handle_cli(parser.parse_args(["countersign", *argv, "--json"]), PLUGIN_ROOT)
            except SystemExit as exc:
                code = int(exc.code or 0)
        return code, json.loads(out.getvalue())

    def test_cli_records_refuses_and_revokes(self):
        from tests.test_land_gate_wiring import POLICY, _review, _revision

        rev = _revision(POLICY)
        base = ("acme/sample", "21", "--expected-head-sha", _HEAD, "--why", "intentional SDK break", "--confirm")
        self._rejected()
        for extra, needle in (((), "--card"), (("--specialist", "sdk"), "--policy-revision"),
                              (("--specialist", "sdk", "--policy-revision", rev, "--card", "t_x"), "excludes --card"),
                              (("--policy-revision", rev), "--specialist")):
            code, res = self._cli(*base, *extra)
            self.assertEqual((code, res["ok"]), (1, False), extra)
            self.assertIn(needle, res["error"], extra)
        code, res = self._cli(*base, "--specialist", "sdk", "--policy-revision", rev,
                              env={"HERMES_KANBAN_TASK": "t_worker"})
        self.assertEqual(code, 1)
        self.assertIn("owner-only", res["error"])
        code, res = self._cli(*base, "--specialist", "maint", "--policy-revision", rev)
        self.assertEqual(code, 1)
        self.assertIn("expected specialist_reviewer_ids ['sdk']", res["error"])
        self.assertEqual(TestCountersignLandFlow._rows("countersign_specialist"), [])
        code, res = self._cli(*base, "--specialist", "sdk", "--policy-revision", rev)
        self.assertEqual((code, res["countersign"]["decision"], res["countersign"]["actor"]),
                         (0, "countersign_specialist", "cli"), res)
        self.assertEqual(_review({"pr_number": _PR})["state"], "countersigned")
        decision_id = res["countersign"]["id"]
        code, res = self._cli("acme/sample", "21", "--revoke", decision_id, "--specialist", "sdk", "--why", "x",
                              "--confirm")
        self.assertEqual(code, 1)
        code, res = self._cli("acme/sample", "21", "--revoke", decision_id, "--why", "risk changed", "--confirm")
        self.assertEqual((code, res["revoked"]["supersedes_id"]), (0, decision_id), res)
        self.assertEqual(_review({"pr_number": _PR})["state"], "blocked")


def mock_branch(head: str) -> Any:
    """`repos.countersign._live_branch` stand-in: ``feat/a`` open at ``head`` on ``main``."""
    from unittest import mock

    from factonio.foundation.ports import ChangeState

    state = ChangeState(forge="local", change_id="feat/a", state="open", head_sha=head, head_branch="feat/a",
                        base_branch="main")
    return mock.patch("factonio.repos.countersign._live_branch", return_value=state)


if __name__ == "__main__":
    unittest.main()
