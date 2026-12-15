"""Unit 3 (`summary-api-enrichment`): additive, read-only `summaries.db` fields on `GET /cards` / `GET /trail`.

Covers the card / workstream names and attention summaries, the Decision Trail ``?q=`` human-name match,
`summary` on `GET /models` / `GET /status`, the read-time barrier re-check, fail-closed degradation on a
missing / corrupt / unreadable store (HTTP 200), zero backfill on reads and the non-blocking drainer kick.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import sys
import time
import unittest
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio import summaries
from factonio.metrics import card_summaries
from tests.test_watchdog_metrics_api import _client, _load_plugin_api

BASE = "/api/plugins/factonio"
WORKSTREAM = "acme-api-names"
OTHER = "acme-api-other"
MODEL = {"phase": "summary", "provider": "openrouter", "model": "cheap-1", "source": "auxiliary.factonio_summary"}
PANEL = "vp_abc123"
IMPL_BODY = "## Factonio Implementation Card\n- Repository: `acme/api`\n- Unit: `webhook-retries`\n"
VERIFY_BODY = f"- Verification panel: `{PANEL}` (rigor=`high`, vendor=`openai`, model=`gpt`)\n"
ATTENTION = {"headline": "Build is waiting for an API key", "detail": "The build needs a key. Add it and unblock."}
ALERT = {"headline": "Build worker went quiet", "detail": "No heartbeat for 40 minutes. Check the worker."}


def _db(home: Path) -> Path:
    return home / "plugin-data" / "factonio" / "summaries.db"


def _seed_cards(home: Path, now: float) -> None:
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing(db_path=home / "kanban.db") as conn:
        _insert_cards(conn, now)


def _insert_cards(conn: Any, now: float) -> None:
    """The `_seed_cards` rows on an open Kanban connection (raw SQL; Hermes only creates the schema)."""

    def task(conn: Any, tid: str, title: str, status: str, skill: str, body: str, result: Any = None,
             workstream: str = WORKSTREAM) -> None:
        conn.execute(
            "INSERT INTO tasks (id, title, assignee, status, tenant, session_id, skills, created_at, started_at, body,"
            " result) VALUES (?, ?, 'factonio', ?, ?, 'sess_n', ?, ?, ?, ?, ?)",
            (tid, title, status, workstream, json.dumps([skill]), now - 900, now - 900, body, result),
        )

    def run(conn: Any, tid: str, started: float, meta: dict[str, Any], outcome: Any = "completed") -> None:
        conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, metadata)"
            " VALUES (?, 'factonio', 'completed', ?, ?, ?, ?)", (tid, started, started + 10, outcome, json.dumps(meta)),
        )

    task(conn, "t_def", "[define] Webhook retries", "done", "factonio:define", "define body")
    run(conn, "t_def", now - 800, {})
    task(conn, "t_imp", "[implement] PR 9 Unit 2: webhook-retries", "blocked", "factonio:implement", IMPL_BODY,
         result="needs_input: missing ACME_KEY secret")
    run(conn, "t_imp", now - 700, {})
    run(conn, "t_imp", now - 100, {"repo": "acme/api", "pr_number": 9}, outcome="blocked")
    task(conn, "t_vd", "[verify:diff] acme/api#9", "done", "factonio:verify-diff", VERIFY_BODY + "acme/api#9")
    run(conn, "t_vd", now - 90, {"verdict": "reject"})
    task(conn, "t_run", "[design] Retry dashboard", "running", "factonio:design", "design body")
    run(conn, "t_run", now - 50, {}, outcome=None)
    task(conn, "t_other", "[define] Other work", "done", "factonio:define", "other", workstream=OTHER)


def _seed_summaries(now: float) -> None:
    put = summaries.put_ready_sync
    put("workstream_name", WORKSTREAM, {"workstream": WORKSTREAM}, {"name": "Reliable webhook retries"}, now=now)
    put("card_name", "t_def", {"title": "x"}, {"name": "Define webhook retry policy"}, now=now)
    put("card_name", "t_imp", {"title": "x"}, {"name": "Retry failed webhook deliveries"}, now=now)
    put("card_name", "t_vd", {"title": "x"}, {"name": "Check the retry diff"}, now=now)
    put("unit_name", f"{WORKSTREAM}::unit:webhook-retries", {"unit": "webhook-retries"}, {"name": "Webhook retry unit"},
        now=now)
    put("unit_name", f"{WORKSTREAM}::pr:acme/api#9", {"pr": 9}, {"name": "Webhook retry PR"}, now=now)
    put("card_attention", "t_imp", {"block_reason": "missing secret"}, ATTENTION, now=now)
    put("watchdog_alert", "t_imp", {"kind": "stale_running", "reason": "no heartbeat for 40 minutes"}, ALERT, now=now)
    put("watchdog_alert", "t_run", {"kind": "silent_start", "reason": "no side effects"}, ALERT, now=now)
    put("watchdog_alert", "t_def", {"kind": "dead_worker", "reason": "pid gone"}, ALERT, now=now)
    put("panel_disagreement", PANEL, {"panel": PANEL}, {"headline": "Reviewers disagree on retries",
                                                        "detail": "One reviewer rejected. Re-evaluate."}, now=now)
    put("gate_hold", "acme/api#9", {"pr": 9}, {"headline": "CI is still red", "detail": "Fix CI, then merge."},
        now=now)


def _rows(home: Path) -> list[tuple[Any, ...]]:
    with contextlib.closing(sqlite3.connect(_db(home))) as conn:
        return conn.execute("SELECT kind, entity_key, status, updated_at FROM summaries ORDER BY 1, 2").fetchall()


@contextlib.contextmanager
def _enabled() -> Iterator[None]:
    with mock.patch("factonio.summaries.resolve_explicit_summary_model", return_value=MODEL):
        yield


def _api(name: str) -> Any:
    return _client(_load_plugin_api(name))


class TestCardsEnrichment(unittest.TestCase):
    def _cards(self, name: str, **params: Any) -> dict[str, Any]:
        resp = _api(name).get(f"{BASE}/cards", params={"session_id": "sess_n", **params})
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    def test_workstream_and_card_fields_are_additive_and_raw_fields_stay(self):
        with isolated_hermes_home() as home:
            now = time.time()
            _seed_cards(home, now)
            _seed_summaries(now)
            body = self._cards("factonio_test_sum_cards_full")
            ws = body["workstreams"][WORKSTREAM]
            self.assertEqual(ws["display_name"], "Reliable webhook retries")
            self.assertEqual(ws["unit_names"], {"unit:webhook-retries": "Webhook retry unit",
                                                "pr:acme/api#9": "Webhook retry PR"})
            self.assertEqual(ws["panel_summaries"][PANEL]["headline"], "Reviewers disagree on retries")
            self.assertEqual(ws["gate_summaries"], {"acme/api#9": {"headline": "CI is still red",
                                                                   "detail": "Fix CI, then merge."}})
            self.assertEqual(ws["mechanical_verifications"], [])
            self.assertEqual((body["workstreams"][OTHER]["display_name"], body["workstreams"][OTHER]["unit_names"]),
                             (None, {}))
            cards = {c["id"]: c for c in body["cards"]}
            imp = cards["t_imp"]
            self.assertEqual(imp["display_title"], "Retry failed webhook deliveries")
            self.assertEqual((imp["title"], imp["block_reason"]),
                             ("[implement] PR 9 Unit 2: webhook-retries", "needs_input: missing ACME_KEY secret"))
            self.assertEqual(imp["attention_summary"], {**ATTENTION, "kind": "card_attention"})
            self.assertEqual(imp["watchdog_alert"]["kind"], "stale_running")
            self.assertEqual(imp["watchdog_alert"]["raw_reason"], "no heartbeat for 40 minutes")
            self.assertEqual(imp["watchdog_alert"]["headline"], ALERT["headline"])
            self.assertIsInstance(imp["watchdog_alert"]["updated_at"], float)
            self.assertEqual(cards["t_def"]["display_title"], "Define webhook retry policy")
            # Boilerplate Verify cards keep deterministic labels even when a name row exists.
            self.assertIsNone(cards["t_vd"]["display_title"])
            # A running card's live alert doubles as its attention summary; done cards drop stale alerts.
            self.assertEqual(cards["t_run"]["attention_summary"], {**ALERT, "kind": "watchdog_alert"})
            self.assertEqual(cards["t_run"]["watchdog_alert"]["kind"], "silent_start")
            self.assertIsNone(cards["t_def"]["watchdog_alert"])
            self.assertIsNone(cards["t_def"]["attention_summary"])
            self.assertEqual({c["id"]: c["display_title"] for c in body["cards"]}["t_other"], None)

    def test_rows_from_an_earlier_run_are_stale(self):
        with isolated_hermes_home() as home:
            now = time.time()
            _seed_cards(home, now)
            _seed_summaries(now - 400)  # before t_imp's latest run (now - 100) and t_run's (now - 50)
            cards = {c["id"]: c for c in self._cards("factonio_test_sum_cards_stale")["cards"]}
            self.assertIsNone(cards["t_imp"]["attention_summary"])
            self.assertIsNone(cards["t_imp"]["watchdog_alert"])
            self.assertIsNone(cards["t_run"]["watchdog_alert"])
            self.assertEqual(cards["t_imp"]["display_title"], "Retry failed webhook deliveries")

    def test_calm_card_ignores_its_attention_row(self):
        with isolated_hermes_home() as home:
            now = time.time()
            _seed_cards(home, now)
            summaries.put_ready_sync("card_attention", "t_run", {"x": 1}, ATTENTION, now=now)
            cards = {c["id"]: c for c in self._cards("factonio_test_sum_cards_calm")["cards"]}
            self.assertIsNone(cards["t_run"]["attention_summary"])

    def test_missing_store_yields_empty_fields_and_is_never_created(self):
        with isolated_hermes_home() as home:
            _seed_cards(home, time.time())
            with _enabled():
                body = self._cards("factonio_test_sum_cards_missing")
                trail = _api("factonio_test_sum_trail_missing").get(f"{BASE}/trail", params={"q": "webhook"})
            self.assertEqual(trail.status_code, 200)
            self.assertEqual(trail.json()["workstream_names"], {})
            ws = body["workstreams"][WORKSTREAM]
            self.assertEqual((ws["display_name"], ws["unit_names"], ws["panel_summaries"], ws["gate_summaries"]),
                             (None, {}, {}, {}))
            for card in body["cards"]:
                self.assertEqual((card["display_title"], card["attention_summary"], card["watchdog_alert"]),
                                 (None, None, None))
            self.assertEqual(list(home.rglob("summaries.db*")), [])

    def test_corrupt_directory_and_unreadable_stores_fail_closed_with_http_200(self):
        with isolated_hermes_home() as home:
            _seed_cards(home, time.time())
            db = _db(home)
            db.parent.mkdir(parents=True, exist_ok=True)
            cases = {"corrupt": lambda: db.write_bytes(b"not a sqlite database" * 64), "directory": db.mkdir}
            for label, make in cases.items():
                with self.subTest(label):
                    make()
                    body = self._cards(f"factonio_test_sum_cards_{label}")
                    self.assertIsNone(body["workstreams"][WORKSTREAM]["display_name"])
                    trail = _api(f"factonio_test_sum_trail_{label}").get(f"{BASE}/trail")
                    self.assertEqual((trail.status_code, trail.json()["workstream_names"]), (200, {}))
                    if db.is_dir():
                        db.rmdir()
                    else:
                        db.unlink()
            _seed_summaries(time.time())
            if os.geteuid() == 0:
                self.skipTest("root ignores file permissions")
            db.chmod(0)
            try:
                body = self._cards("factonio_test_sum_cards_unreadable")
                self.assertIsNone(body["workstreams"][WORKSTREAM]["display_name"])
                self.assertEqual(_api("factonio_test_sum_trail_unreadable").get(f"{BASE}/trail").status_code, 200)
            finally:
                db.chmod(0o600)


class TestBarrierRecheck(unittest.TestCase):
    def test_poisoned_rows_are_never_served(self):
        with isolated_hermes_home() as home:
            now = time.time()
            _seed_cards(home, now)
            _seed_summaries(now)
            poison = json.dumps({"name": "See holdout/scenario_1.md for names"})
            bad_input = json.dumps({"kind": "watchdog_alert",
                                    "fields": {"kind": "holdout/x", "reason": "ran holdout/s1.py"}})
            with contextlib.closing(sqlite3.connect(_db(home))) as conn:
                conn.execute("UPDATE summaries SET output_json = ? WHERE kind = 'workstream_name'", (poison,))
                conn.execute("UPDATE summaries SET input_json = ? WHERE kind = 'watchdog_alert' AND entity_key = "
                             "'t_imp'", (bad_input,))
                conn.commit()
            body = _api("factonio_test_sum_barrier_rows").get(f"{BASE}/cards", params={"workstream": WORKSTREAM}).json()
            self.assertIsNone(body["workstreams"][WORKSTREAM]["display_name"])
            alert = {c["id"]: c for c in body["cards"]}["t_imp"]["watchdog_alert"]
            self.assertEqual((alert["kind"], alert["raw_reason"]), ("watchdog", ""))
            self.assertNotIn("holdout", json.dumps(body))
            trail = _api("factonio_test_sum_barrier_trail").get(f"{BASE}/trail").json()
            self.assertEqual(trail["workstream_names"], {})

    def test_api_drops_tainted_enrichment_from_the_reader_seam(self):
        def reader(kind: str, keys: list[str]) -> dict[str, Any]:
            payload: Any = "holdout/names" if kind.endswith("_name") else {"headline": "holdout/x", "detail": "d"}
            return {k: {"payload": payload, "fields": {}, "created_at": 0.0, "updated_at": 0.0} for k in keys}

        with isolated_hermes_home() as home:
            _seed_cards(home, time.time())
            with mock.patch("factonio.metrics.read_summary_details", side_effect=reader):
                body = _api("factonio_test_sum_barrier_seam").get(f"{BASE}/cards", params={"workstream": WORKSTREAM}).json()
            ws = body["workstreams"][WORKSTREAM]
            self.assertIsNone(ws["display_name"])
            self.assertEqual((ws["unit_names"], ws["panel_summaries"], ws["gate_summaries"]), ({}, {}, {}))
            for card in body["cards"]:
                self.assertIsNone(card["display_title"])
                self.assertIsNone(card["attention_summary"])
                self.assertIsNone(card["watchdog_alert"])
            self.assertNotIn("holdout", json.dumps(body))


class TestNoBackfillAndKick(unittest.TestCase):
    def test_reads_never_enqueue_or_write(self):
        with isolated_hermes_home() as home:
            now = time.time()
            _seed_cards(home, now)
            summaries.put_ready_sync("card_name", "t_def", {"title": "x"}, {"name": "Define the policy"}, now=now)
            before = _rows(home)
            with _enabled(), mock.patch("factonio.summaries.worker.kick_drainer") as kick:
                for name in ("a", "b"):
                    _api(f"factonio_test_sum_nobackfill_{name}").get(f"{BASE}/cards", params={"workstream": WORKSTREAM})
                    _api(f"factonio_test_sum_nobackfill_t{name}").get(f"{BASE}/trail", params={"q": "define"})
                _api("factonio_test_sum_nobackfill_status").get(f"{BASE}/status")
            self.assertEqual(_rows(home), before)
            kick.assert_not_called()  # no due pending rows: nothing to drain

    def test_due_pending_rows_kick_the_drainer_without_blocking(self):
        with isolated_hermes_home() as home:
            _seed_cards(home, time.time())
            with _enabled():
                self.assertIsNotNone(summaries.enqueue_summary("card_name", "t_def", {"title": "x"}))
            with mock.patch("factonio.summaries.worker.kick_drainer") as kick:
                self.assertEqual(_api("factonio_test_sum_kick_cards").get(f"{BASE}/cards").status_code, 200)
                self.assertEqual(_api("factonio_test_sum_kick_trail").get(f"{BASE}/trail").status_code, 200)
            self.assertEqual(kick.call_count, 2)

    def test_kick_failure_never_breaks_a_read(self):
        with isolated_hermes_home() as home:
            _seed_cards(home, time.time())
            with mock.patch("factonio.summaries.kick_drainer_if_pending", side_effect=RuntimeError("no threads")):
                self.assertEqual(_api("factonio_test_sum_kick_err_c").get(f"{BASE}/cards").status_code, 200)
                self.assertEqual(_api("factonio_test_sum_kick_err_t").get(f"{BASE}/trail").status_code, 200)


class TestTrailHumanNames(unittest.TestCase):
    def _seed(self) -> None:
        from factonio import trail

        trail.log_decision("start_workstream", workstream=WORKSTREAM, why="kick off", evidence={"kind": "feature"})
        trail.log_decision("start_workstream", workstream=OTHER, why="kick off", evidence={"kind": "feature"})
        now = time.time()
        summaries.put_ready_sync("workstream_name", WORKSTREAM, {"t": 1}, {"name": "Reliable webhook retries"}, now=now)

    def test_q_matches_human_name_and_raw_slug(self):
        with isolated_hermes_home():
            self._seed()
            client = _api("factonio_test_sum_trail_q")
            for q in ("WEBHOOK retries", WORKSTREAM):
                body = client.get(f"{BASE}/trail", params={"q": q}).json()
                self.assertEqual({d["workstream"] for d in body["decisions"]}, {WORKSTREAM}, q)
                self.assertEqual(body["summary"]["total"], 1, q)
            body = client.get(f"{BASE}/trail").json()
            self.assertEqual(body["workstream_names"], {WORKSTREAM: "Reliable webhook retries"})
            self.assertEqual(body["filters"], {"workstream": None, "repo": None, "phase": None, "card_id": None,
                                               "limit": 100})
            self.assertEqual(client.get(f"{BASE}/trail", params={"q": "holdout webhook"}).json()["decisions"], [])

    def test_trail_payload_ignores_tainted_or_malformed_names(self):
        from factonio import trail

        with isolated_hermes_home():
            self._seed()
            names = {WORKSTREAM: "holdout/zzqq", OTHER: "Other effort", 5: "x", "t": None}
            got = trail.trail_payload(q="other effort", extra_workstream_names=names)
            self.assertEqual({d["workstream"] for d in got["decisions"]}, {OTHER})
            self.assertEqual(trail.trail_payload(q="holdout", extra_workstream_names=names)["decisions"], [])
            self.assertEqual(trail.trail_payload(q="zzqq", extra_workstream_names=names)["decisions"], [])
            self.assertEqual(trail.trail_payload(q="other effort", extra_workstream_names=["x"])["decisions"], [])
            self.assertNotIn("extra_workstream_names", trail.trail_payload(extra_workstream_names=names)["filters"])


class TestModelsAndStatusSummarySlot(unittest.TestCase):
    def test_summary_slot_is_off_until_configured(self):
        with isolated_hermes_home() as home:
            (home / "config.yaml").write_text("model:\n  provider: openai\n  default: m\n", encoding="utf-8")
            client = _api("factonio_test_sum_models_off")
            for route in ("models", "status"):
                self.assertEqual(client.get(f"{BASE}/{route}").json()["models"]["summary"],
                                 {"phase": "summary", "provider": None, "model": None, "source": "off",
                                  "reasoning_effort": None, "reasoning_effort_source": "unset",
                                  "reasoning_effort_warning": None}, route)
            (home / "config.yaml").write_text(
                "model:\n  provider: openai\n  default: m\nauxiliary:\n  factonio_summary:\n"
                "    provider: openrouter\n    model: cheap-1\n", encoding="utf-8")
            summary = _api("factonio_test_sum_models_on").get(f"{BASE}/models").json()["models"]["summary"]
            self.assertEqual((summary["model"], summary["source"]), ("cheap-1", "auxiliary.factonio_summary"))
            self.assertFalse(_db(home).exists())


class TestCardSummaryHelpers(unittest.TestCase):
    def test_unit_key_candidates_cover_every_stable_form(self):
        card = {"phase": "implement", "id": "t_1", "unit": "u-a", "pr": {"repo": "Acme/API", "number": 3},
                "local_target": None}
        self.assertEqual(card_summaries.unit_key_candidates(card), {"unit:u-a", "card:t_1", "pr:acme/api#3"})
        verify = {"phase": "verify-diff", "id": "t_2", "local_target": {"branch": "feat/x"}}
        self.assertEqual(card_summaries.unit_key_candidates(verify), {"local:feat/x"})
        self.assertEqual(card_summaries.unit_key_candidates({"phase": "define", "id": "t_3", "unit": "u"}), set())

    def test_canonical_and_legacy_phases_yield_identical_unit_keys(self):
        legacy = {"build": "implement", "verify-code": "verify-diff", "verify-behavior": "verify-blackbox"}
        targets = ({}, {"local_target": {"branch": "feat/oauth"}}, {"pr": {"repo": "Acme/API", "number": 7}})
        for phase, old in legacy.items():
            for target in targets:
                for slug in (None, "oauth-refresh"):
                    card = {"phase": phase, "id": "t_root", "unit": slug, **target}
                    self.assertEqual(card_summaries.unit_key_candidates(card),
                                     card_summaries.unit_key_candidates({**card, "phase": old}), (phase, target, slug))
        # Unstamped root Build: `card:<root-id>` on every lifecycle stage; a stamped slug adds `unit:<slug>`.
        for target in targets:
            keys = card_summaries.unit_key_candidates({"phase": "build", "id": "t_root", **target})
            self.assertIn("card:t_root", keys)
            self.assertIn("unit:oauth-refresh", card_summaries.unit_key_candidates(
                {"phase": "verify-behavior", "id": "t_vb", "unit": "oauth-refresh", **target}))
        self.assertNotIn("card:t_vc", card_summaries.unit_key_candidates({"phase": "verify-code", "id": "t_vc"}))
        for phase in ("Build", " build", "define", None, 3):
            self.assertEqual(card_summaries.unit_key_candidates({"phase": phase, "id": "t_x", "unit": "u"}), set())

    def test_canonical_cards_enrich_like_legacy_cards(self):
        names = {"t_root": "OAuth refresh flow", "t_vc": "Never shown", "t_vb": "Never shown"}
        units = {f"{WORKSTREAM}::card:t_root": "OAuth unit", f"{WORKSTREAM}::unit:oauth-refresh": "Stamped OAuth unit"}

        def read(kind: str, keys: list[str]) -> dict[str, Any]:
            table = {"card_name": names, "unit_name": units}.get(kind, {})
            return {k: {"payload": table[k]} for k in keys if k in table}

        def enrich(build: str, code: str, behavior: str) -> tuple[Any, Any]:
            cards = [{"id": "t_root", "workstream": WORKSTREAM, "phase": build, "status": "done", "title": "Root"},
                     {"id": "t_retry", "workstream": WORKSTREAM, "phase": "implement", "status": "running", "unit": "oauth-refresh",
                      "local_target": {"branch": "feat/oauth"}, "title": "Retry"},
                     {"id": "t_vc", "workstream": WORKSTREAM, "phase": code, "status": "done", "title": "Code Check"},
                     {"id": "t_vb", "workstream": WORKSTREAM, "phase": behavior, "status": "done", "title": "Behavior Check"}]
            workstreams: dict[str, dict[str, Any]] = {WORKSTREAM: {}}
            with mock.patch("factonio.metrics.read_summary_details", side_effect=read):
                card_summaries.enrich_with_summaries(cards, workstreams, {})
            return workstreams[WORKSTREAM]["unit_names"], {c["id"]: c["display_title"] for c in cards}

        canonical = enrich("build", "verify-code", "verify-behavior")
        self.assertEqual(canonical, enrich("implement", "verify-diff", "verify-blackbox"))
        self.assertEqual(canonical[0], {"card:t_root": "OAuth unit", "unit:oauth-refresh": "Stamped OAuth unit"})
        self.assertEqual(canonical[1], {"t_root": "OAuth refresh flow", "t_retry": None, "t_vc": None, "t_vb": None})

    def test_boilerplate_verify_and_gate_key(self):
        self.assertTrue(card_summaries.is_boilerplate_verify({"phase": "other", "title": "[verify:formal] x"}))
        self.assertTrue(card_summaries.is_boilerplate_verify({"phase": "verify-blackbox", "title": "x"}))
        self.assertFalse(card_summaries.is_boilerplate_verify({"phase": "implement", "title": "[implement] x"}))
        for phase in ("verify-code", "verify-behavior", "verify-diff"):
            self.assertTrue(card_summaries.is_boilerplate_verify({"phase": phase, "title": "Check"}), phase)
        self.assertFalse(card_summaries.is_boilerplate_verify({"phase": "build", "title": "[build] x"}))
        self.assertEqual(card_summaries.gate_key({"pr": {"repo": "Acme/API", "number": 7}}), "acme/api#7")
        for pr in (None, {"repo": "a/b", "number": True}, {"repo": " ", "number": 1}, {"repo": "a/b", "number": 0}):
            self.assertIsNone(card_summaries.gate_key({"pr": pr}), pr)

    def test_freshness_and_attention_rules(self):
        self.assertTrue(card_summaries.is_fresh({"created_at": 5.0}, None))
        self.assertTrue(card_summaries.is_fresh({"created_at": 5.0}, 5.0))
        self.assertFalse(card_summaries.is_fresh({"created_at": 4.0}, 5.0))
        self.assertFalse(card_summaries.is_fresh({"created_at": float("nan")}, 5.0))
        for card in ({"status": "triage"}, {"verdict": "inconclusive"}, {"last_error": "boom"}):
            self.assertTrue(card_summaries.needs_attention(card), card)
        self.assertFalse(card_summaries.needs_attention({"status": "running", "verdict": "pass"}))
        entry = {"payload": ALERT, "fields": {}, "created_at": 1.0, "updated_at": 2.0}
        self.assertIsNone(card_summaries.watchdog_alert({"status": "archived"}, entry, None))
        self.assertEqual(card_summaries.watchdog_alert({"status": "running"}, entry, None),
                         {**ALERT, "kind": "watchdog", "raw_reason": "", "updated_at": 2.0})


if __name__ == "__main__":
    unittest.main()
