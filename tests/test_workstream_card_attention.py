"""An audit verdict remains visible without putting a healthy Workstream in Attention."""

import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from hermes_cli import kanban_db
from hermes_cli.kanban_db_connect import connect_closing

from tests._env import isolated_hermes_home


class TestWorkstreamCardAttention(unittest.TestCase):
    def test_completed_audit_is_history_not_framing_attention(self):
        with isolated_hermes_home(stores=True) as home:
            from dashboard.plugin_api import router

            with connect_closing(home / "kanban.db") as db:
                for title, verdict in (("[define] Scope", "pass"), ("[review] Audit", "reject")):
                    cid = kanban_db.create_task(db, title=title, assignee="factonio", tenant="ws-audit",
                                                session_id="ses-audit")
                    self.assertIsNotNone(kanban_db.claim_task(db, cid))
                    self.assertTrue(kanban_db.complete_task(db, cid, summary=title, metadata={"verdict": verdict}))

            app = FastAPI()
            prefix = "/api/plugins/factonio"
            app.include_router(router, prefix=prefix)
            with TestClient(app) as client:
                cards = client.get(prefix + "/cards?workstream=ws-audit")
                summaries = client.get(prefix + "/workstreams?session_id=ses-audit")
                detail = client.get(prefix + "/v2/workstreams/ws-audit")
                for response in (cards, summaries, detail):
                    self.assertEqual(response.status_code, 200, response.text)
                self.assertIn(("other", "done", "reject"), [
                    (c["phase"], c["status"], c["verdict"]) for c in cards.json()["cards"]
                ])
                summary, = summaries.json()["workstreams"]
                self.assertEqual((summary["workstream"], summary["card_count"]), ("ws-audit", 2))
                self.assertEqual(summary["framing"], {"define": "done", "design": None})
                self.assertEqual(summary["units"], [])
                self.assertEqual(summary["state"], "completed")
                self.assertEqual(summary["unresolved_attention"], 0)
                self.assertIsNone(summary["shared_attention"])
                self.assertIsNone(summary["attention_subtitle"])
                self.assertEqual(detail.json()["status"], "waiting")


# --- Table-driven regressions: only Unit and Framing Cards raise card-level Workstream Attention -----------------

PREFIX = "/api/plugins/factonio"
SESSION = "ses-matrix"
# Each ineligible phase as the board classifies it (Formal Check stays ``other`` on the wire).
INELIGIBLE = {
    "other": ("[review] Audit", None, "other"),
    "verify-specialist": ("[specialist:security] Review", ["factonio:verify-specialist"], "verify-specialist"),
    "assess": ("[assess] Retry", ["factonio:assess"], "assess"),
    "verify-formal": ("[verify:formal] Proof", ["factonio:verify-formal"], "other"),
}
SIGNALS = ("reject", "inconclusive", "hard_block", "needs_input", "triage", "running")
# (summary state, v2 status) of a passed Define plus one ineligible Card with that signal.
EXPECTED = {"needs_input": ("active", "needs_you"), "running": ("active", "in_progress")}
CARD_STATE = {"reject": ("done", "reject"), "inconclusive": ("done", "inconclusive"), "hard_block": ("blocked", None),
              "needs_input": ("blocked", None), "triage": ("triage", None), "running": ("running", None)}
ELIGIBLE = {"define": "[define] Scope", "design": "[design] Look", "build": "[build] Unit",
            "verify-code": "[verify:code] Check", "verify-behavior": "[verify:behavior] Check"}


def _add(db, ws, title, signal, skills=None, summary=None, parents=()):
    cid = kanban_db.create_task(db, title=title, assignee="factonio", tenant=ws, session_id=SESSION,
                                skills=skills, parents=list(parents), triage=signal == "triage")
    if signal == "triage":
        return cid
    assert kanban_db.claim_task(db, cid) is not None
    if signal in ("pass", "reject", "inconclusive"):
        assert kanban_db.complete_task(db, cid, summary=summary or title, metadata={"verdict": signal})
    elif signal in ("hard_block", "needs_input"):
        kind = "needs_input" if signal == "needs_input" else "capability"
        assert kanban_db.block_task(db, cid, reason=summary or "Owner input", kind=kind)
    return cid


class TestWorkstreamCardAttentionMatrix(unittest.TestCase):
    """One board: a control (passed Define only), every ineligible phase x signal, every eligible phase rejecting
    and a mixed Unit failure + ineligible failures workstream; all read through the Dashboard HTTP API."""

    @classmethod
    def setUpClass(cls):
        cls._home = isolated_hermes_home(stores=True)
        home = cls._home.__enter__()
        from dashboard.plugin_api import router

        cls.ids = {}
        with connect_closing(home / "kanban.db") as db:
            _add(db, "ws-control", "[define] Scope", "pass")
            for phase, (title, skills, _) in INELIGIBLE.items():
                for signal in SIGNALS:
                    ws = f"ws-{phase}-{signal}".replace("_", "-")
                    _add(db, ws, "[define] Scope", "pass")
                    cls.ids[ws] = _add(db, ws, title, signal, skills)
            for phase, title in ELIGIBLE.items():
                ws = f"ws-eligible-{phase}"
                if phase != "define":
                    _add(db, ws, "[define] Scope", "pass")
                cls.ids[ws] = _add(db, ws, title, "reject", ["factonio:" + phase] if phase != "define" else None)
            _add(db, "ws-mixed", "[define] Scope", "pass")
            build = _add(db, "ws-mixed", "[build] Unit", "pass")
            cls.ids["ws-mixed"] = _add(db, "ws-mixed", "[verify:code] Check", "reject", summary="Unit failure",
                                       parents=[build])
            _add(db, "ws-mixed", "[review] Audit", "reject", summary="Audit finding")
            _add(db, "ws-mixed", "[specialist:security] Review", "hard_block", ["factonio:verify-specialist"],
                 summary="Specialist blocked")
            _add(db, "ws-mixed", "[verify:formal] Proof", "inconclusive", ["factonio:verify-formal"],
                 summary="Proof inconclusive")
        app = FastAPI()
        app.include_router(router, prefix=PREFIX)
        cls.client = TestClient(app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        cls._home.__exit__(None, None, None)

    def get(self, path):
        response = self.client.get(PREFIX + path)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def summaries(self):
        body = self.get(f"/workstreams?session_id={SESSION}")
        return {row["workstream"]: row for row in body["workstreams"]}, body["counts"]

    def v2(self):
        return {row["workstream"]: row for row in self.get("/v2/workstreams")["workstreams"]}

    def test_ineligible_phases_never_raise_attention(self):
        rows, _ = self.summaries()
        v2 = self.v2()
        inbox = {item.get("card_id"): item for item in self.get("/v2/inbox")["items"]}
        control = rows["ws-control"]
        self.assertEqual((control["state"], control["unresolved_attention"]), ("completed", 0))
        for phase, (_, _, wire_phase) in INELIGIBLE.items():
            for signal in SIGNALS:
                ws = f"ws-{phase}-{signal}".replace("_", "-")
                with self.subTest(phase=phase, signal=signal):
                    cid, row = self.ids[ws], rows[ws]
                    cards = self.get(f"/cards?workstream={ws}")
                    card, = [c for c in cards["cards"] if c["id"] == cid]
                    self.assertEqual((card["phase"], card["status"], card["verdict"]), (wire_phase, *CARD_STATE[signal]))
                    state, status = EXPECTED.get(signal, (control["state"], "waiting"))
                    self.assertEqual(row["state"], state)
                    self.assertEqual((row["unresolved_attention"], row["shared_attention"], row["attention_subtitle"]),
                                     (0, None, None))
                    self.assertEqual(cards["counts"]["unresolved_attention"], 0)
                    raw = {"reject": "rejected", "inconclusive": "inconclusive", "hard_block": "blocked",
                           "needs_input": "blocked", "triage": "triage", "running": "running"}[signal]
                    self.assertEqual(cards["counts"][raw], 1)  # raw tallies keep the Card
                    if signal != "running":
                        self.assertEqual(cards["counts"]["attention"], 1)
                    detail = self.get(f"/v2/workstreams/{ws}")
                    self.assertEqual((v2[ws]["status"], detail["status"]), (status, status))
                    needs_reply = signal == "needs_input"
                    self.assertEqual(row["human_badge"], "Needs reply" if needs_reply else None)
                    self.assertEqual((v2[ws]["needs_you_count"], detail["needs_you_count"]),
                                     (int(needs_reply), int(needs_reply)))
                    if needs_reply:
                        self.assertEqual((inbox[cid]["kind"], inbox[cid]["needs_you"]), ("reply_blocked", True))
                    else:
                        self.assertNotIn(cid, inbox)
                    running = signal == "running"
                    self.assertEqual((row["has_stray_running"], row["can_archive"]), (running, not running))
                    self.assertEqual(v2[ws]["active"], signal not in ("reject", "inconclusive"))  # a live Card

    def test_eligible_phases_still_raise_attention_and_only_framing_is_shared(self):
        rows, _ = self.summaries()
        for phase in ELIGIBLE:
            with self.subTest(phase=phase):
                ws = f"ws-eligible-{phase}"
                row = rows[ws]
                self.assertEqual((row["state"], row["unresolved_attention"]), ("attention", 1))
                self.assertEqual(row["shared_attention"], "reject" if phase in ("define", "design") else None)
                self.assertEqual(self.get(f"/cards?workstream={ws}")["counts"]["unresolved_attention"], 1)
                if phase not in ("design",):  # a done Design also awaits the owner's approval (needs_you)
                    self.assertEqual(self.get(f"/v2/workstreams/{ws}")["status"], "attention")

    def test_mixed_unit_failure_alone_drives_attention(self):
        rows, _ = self.summaries()
        row = rows["ws-mixed"]
        self.assertEqual((row["state"], row["unresolved_attention"], row["shared_attention"]), ("attention", 1, None))
        self.assertEqual(row["attention_subtitle"], {"text": "Unit failure", "tone": "bad"})
        self.assertEqual([u["state"] for u in row["units"]], ["attention"])
        cards = self.get("/cards?workstream=ws-mixed")
        self.assertEqual(cards["counts"]["unresolved_attention"], 1)
        self.assertEqual((cards["counts"]["rejected"], cards["counts"]["inconclusive"], cards["counts"]["blocked"]),
                         (2, 1, 1))
        self.assertEqual((self.v2()["ws-mixed"]["status"], self.get("/v2/workstreams/ws-mixed")["status"]),
                         ("attention", "attention"))

    def test_session_cards_and_status_totals_agree_across_reads(self):
        rows, counts = self.summaries()
        expected = len(ELIGIBLE) + 1  # each eligible rejection plus the mixed Unit failure
        self.assertEqual(counts["unresolved_attention"], expected)
        self.assertEqual(sum(r["unresolved_attention"] for r in rows.values()), expected)
        self.assertEqual(sum(self.get(f"/cards?workstream={ws}")["counts"]["unresolved_attention"] for ws in rows),
                         expected)
        status = self.get("/status")["counts"]
        self.assertEqual(status["unresolved_attention"], expected)
        self.assertGreater(status["attention"], expected)  # raw tallies still include the excluded Cards
        self.assertEqual(self.summaries(), (rows, counts))
        self.assertEqual(self.get("/status")["counts"], status)


def _pure(cid, phase, signal, at, **extra):
    status, verdict = {"pass": ("done", "pass"), **CARD_STATE}[signal]
    kind = {"needs_input": "needs_input", "hard_block": "capability"}.get(signal)
    return {"id": cid, "title": f"[{phase}] {cid}", "phase": phase, "status": status, "verdict": verdict,
            "block_kind": kind, "created_at": at, "summary": f"{phase} {signal}", **extra}


class TestCardAttentionPureSummary(unittest.TestCase):
    """The summary boundary itself, including a literal ``verify-formal`` phase the board never serves."""

    def summarize(self, cards):
        from factonio.metrics.workstream_summary import summarize_workstream, workstream_unresolved_attention

        summary = summarize_workstream("ws-pure", cards, {}, [])
        self.assertEqual(workstream_unresolved_attention(cards), summary["unresolved_attention"])
        return summary

    def test_ineligible_phases_match_the_eligible_only_control(self):
        define = _pure("t_def", "define", "pass", 100)
        control = self.summarize([define])
        for phase in INELIGIBLE:
            for signal in SIGNALS:
                with self.subTest(phase=phase, signal=signal):
                    summary = self.summarize([define, _pure("t_x", phase, signal, 200)])
                    self.assertEqual(summary["state"], EXPECTED.get(signal, (control["state"],))[0])
                    for field in ("unresolved_attention", "shared_attention", "attention_subtitle", "units"):
                        self.assertEqual(summary[field], control[field], field)
                    self.assertEqual(summary["card_count"], 2)
                    self.assertEqual(summary["human_badge"], "Needs reply" if signal == "needs_input" else None)
                    self.assertEqual(summary["has_stray_running"], signal == "running")

    def test_every_eligible_phase_and_legacy_spelling_raises_attention(self):
        for phase in (*ELIGIBLE, "implement", "verify-diff", "verify-blackbox"):
            for signal in ("reject", "inconclusive", "hard_block", "triage"):
                with self.subTest(phase=phase, signal=signal):
                    summary = self.summarize([_pure("t_e", phase, signal, 100)])
                    self.assertEqual((summary["state"], summary["unresolved_attention"]), ("attention", 1))
                    framing = phase in ("define", "design")
                    self.assertEqual(summary["shared_attention"] is not None, framing)

    def test_mixed_scope_counts_only_the_eligible_failure(self):
        cards = [_pure("t_def", "define", "pass", 100), _pure("t_b", "build", "pass", 110),
                 _pure("t_v", "verify-code", "reject", 120, parents=["t_b"]),
                 *(_pure(f"t_{i}", phase, "reject", 130 + i) for i, phase in enumerate(INELIGIBLE))]
        summary = self.summarize(cards)
        self.assertEqual((summary["state"], summary["unresolved_attention"], summary["shared_attention"]),
                         ("attention", 1, None))
        self.assertEqual(summary["attention_subtitle"], {"text": "verify-code reject", "tone": "bad"})


if __name__ == "__main__":
    unittest.main()
