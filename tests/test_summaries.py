"""Opt-in `summary` model slot (`factonio_summary`) and the Config & Storage layer `summaries/` cache, queue and drainer."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sqlite3
import sys
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio import summaries
from factonio.summaries import core, store, worker

MODEL = {"phase": "summary", "provider": "openrouter", "model": "cheap-1", "source": "auxiliary.factonio_summary"}
NAME_OK = json.dumps({"name": "Plain names for factory work"})
ATTN_OK = json.dumps({"headline": "Build card is waiting on you", "detail": "It asked a question. Answer it."})
ALERT_FIELDS = {"kind": "stale_running", "reason": "no heartbeat for 40 minutes", "card_title": "[implement] Unit 1"}


def _db(home: Path) -> Path:
    return home / "plugin-data" / "factonio" / "summaries.db"


def _rows(home: Path) -> list[dict[str, Any]]:
    with contextlib.closing(sqlite3.connect(_db(home))) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute("SELECT * FROM summaries ORDER BY created_at, entity_key")]


@contextlib.contextmanager
def _enabled(model: Any = MODEL) -> Iterator[None]:
    with mock.patch("factonio.summaries.resolve_explicit_summary_model", return_value=model):
        yield


def _aux_config(home: Path, *, summary: bool) -> None:
    text = "model:\n  provider: openai\n  default: model-default\n"
    if summary:
        text += "auxiliary:\n  factonio_summary:\n    provider: openrouter\n    model: cheap-1\n"
    (home / "config.yaml").write_text(text, encoding="utf-8")


class _FakeLlm:
    """``ctx.llm`` stand-in: records ``complete`` calls, replies with ``reply`` (raised when an exception)."""

    def __init__(self, reply: Any) -> None:
        self.reply, self.calls = reply, []

    def complete(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        if isinstance(self.reply, BaseException):
            raise self.reply
        return mock.Mock(text=self.reply)


@contextlib.contextmanager
def _bound_llm(llm: Any) -> Iterator[None]:
    summaries.set_plugin_llm(llm)
    try:
        yield
    finally:
        summaries.set_plugin_llm(None)


class TestSummaryModelSlot(unittest.TestCase):
    def test_aux_slot_is_registered_separately_from_watchdog(self):
        from factonio.config.config import AUX_TASK_SPECS
        from factonio.foundation.vocabulary import OPT_IN_PHASES, PHASES

        by_key = {s["key"]: s for s in AUX_TASK_SPECS}
        self.assertEqual(by_key["factonio_summary"]["phase"], "summary")
        self.assertEqual(by_key["factonio_watchdog"]["phase"], "watchdog")
        self.assertEqual(by_key["factonio_evidence"]["phase"], "evidence")
        self.assertEqual(len(AUX_TASK_SPECS), 7)
        self.assertIn("summary", PHASES)
        self.assertEqual(OPT_IN_PHASES, frozenset({"summary"}))

    def test_unset_summary_is_off_and_never_uses_the_profile_default(self):
        from factonio.config.config import resolve_all_phase_models, resolve_explicit_summary_model, resolve_phase_model

        with isolated_hermes_home() as home:
            _aux_config(home, summary=False)
            self.assertEqual(resolve_phase_model("summary"),
                             {"phase": "summary", "provider": None, "model": None, "source": "off",
                              "reasoning_effort": None, "reasoning_effort_source": "unset",
                              "reasoning_effort_warning": None})
            self.assertEqual(resolve_phase_model("watchdog")["model"], "model-default")
            self.assertEqual(resolve_phase_model("watchdog")["source"], "profile:factonio")
            self.assertIsNone(resolve_explicit_summary_model())
            self.assertEqual(resolve_all_phase_models()["summary"]["source"], "off")
            self.assertFalse(_db(home).exists())

    def test_auxiliary_then_repo_override_precedence(self):
        from factonio.config.config import resolve_explicit_summary_model, resolve_phase_model, save_repos_store

        with isolated_hermes_home() as home:
            _aux_config(home, summary=True)
            info = resolve_phase_model("summary")
            self.assertEqual((info["provider"], info["model"], info["source"]),
                             ("openrouter", "cheap-1", "auxiliary.factonio_summary"))
            self.assertEqual(resolve_explicit_summary_model(), info)
            save_repos_store({"acme-api": {"repo": "acme/api", "path": str(home),
                                           "models": {"summary": {"provider": "google", "model": "flash"}}}})
            repo_info = resolve_explicit_summary_model("acme-api")
            assert repo_info is not None
            self.assertEqual((repo_info["model"], repo_info["source"]), ("flash", "repo:acme-api.models.summary"))
            self.assertEqual(resolve_phase_model("watchdog")["source"], "profile:factonio")

    def test_repo_override_alone_enables_only_that_repo(self):
        from factonio.config.config import resolve_explicit_summary_model, save_repos_store

        with isolated_hermes_home() as home:
            _aux_config(home, summary=False)
            save_repos_store({"acme-api": {"repo": "acme/api", "path": str(home), "models": {"summary": "tiny"}}})
            self.assertIsNone(resolve_explicit_summary_model())
            self.assertIsNone(resolve_explicit_summary_model("zzz-unknown"))
            self.assertEqual((resolve_explicit_summary_model("acme-api") or {}).get("model"), "tiny")

    def test_resolution_errors_fail_closed_to_none(self):
        from factonio.config import config

        with mock.patch.object(config, "resolve_phase_model", side_effect=RuntimeError("boom")):
            self.assertIsNone(config.resolve_explicit_summary_model())


class TestModelsCommand(unittest.TestCase):
    def _run(self, *argv: str) -> str:
        from factonio.entrypoints.commands import register_cli

        captured: dict[str, Any] = {}

        class _Ctx:
            def register_cli_command(self, name: str, **kw: Any) -> None:
                captured.update(kw)

        register_cli(_Ctx(), PLUGIN_ROOT)
        parser = argparse.ArgumentParser(prog="hermes factonio")
        captured["setup_fn"](parser)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            captured["handler_fn"](parser.parse_args(list(argv)))
        return out.getvalue()

    def test_models_shows_off_when_unset_and_json_is_structured(self):
        with isolated_hermes_home() as home:
            _aux_config(home, summary=False)
            text = self._run("models")
            line = next(ln for ln in text.splitlines() if ln.strip().startswith("summary"))
            self.assertIn("Off (not configured)", line)
            self.assertIn("(off)", line)
            self.assertNotIn("model-default", line)
            data = json.loads(self._run("--json", "models"))
            self.assertEqual(data["models"]["summary"],
                             {"phase": "summary", "provider": None, "model": None, "source": "off",
                              "reasoning_effort": None, "reasoning_effort_source": "unset",
                              "reasoning_effort_warning": None})
            self.assertFalse(_db(home).exists())

    def test_models_phase_selector_accepts_summary(self):
        with isolated_hermes_home() as home:
            _aux_config(home, summary=False)
            text = self._run("models", "--phase", "summary")
            self.assertIn("Off (not configured)", text)
            self.assertNotIn("watchdog", text.split("\n\n")[0])
            data = json.loads(self._run("--json", "models", "--phase", "Summary"))
            self.assertEqual((data["phase"], data["models"]["summary"]["source"]), ("summary", "off"))

    def test_models_shows_the_configured_summary_model(self):
        with isolated_hermes_home() as home:
            _aux_config(home, summary=True)
            line = next(ln for ln in self._run("models").splitlines() if ln.strip().startswith("summary"))
            self.assertIn("openrouter/cheap-1", line)
            self.assertNotIn("Off", line)


class TestSummaryStore(unittest.TestCase):
    def test_reads_never_create_the_db_and_fail_closed(self):
        with isolated_hermes_home(fresh=True) as home:
            self.assertEqual(summaries.read_ready("card_name"), {})
            self.assertIsNone(summaries.lookup_digest("card_name", "t_1", "d"))
            self.assertFalse(summaries.has_due_pending())
            self.assertEqual(summaries.claim_due_pending(), [])
            self.assertIsNone(summaries.kick_drainer())
            self.assertIsNone(summaries.kick_drainer_if_pending())
            self.assertFalse(_db(home).exists())
            self.assertFalse(_db(home).parent.exists())

    def test_directory_corrupt_and_unopenable_dbs_read_as_empty(self):
        with isolated_hermes_home() as home:
            _db(home).mkdir(parents=True)
            self.assertEqual(summaries.read_ready("card_name", ["t_1"]), {})
            self.assertFalse(summaries.has_due_pending())
            self.assertEqual(summaries.claim_due_pending(), [])
            _db(home).rmdir()
            _db(home).write_bytes(b"this is not a sqlite database" * 100)
            self.assertEqual(summaries.read_ready("card_name"), {})
            self.assertIsNone(summaries.lookup_digest("card_name", "t_1", "d"))
            self.assertFalse(summaries.has_due_pending())
            with mock.patch.object(store.sqlite3, "connect", side_effect=sqlite3.OperationalError("nope")):
                self.assertIsNone(store.open_summaries_ro(_db(home)))

    def test_enqueue_is_idempotent_and_creates_a_wal_db_with_constraints(self):
        with isolated_hermes_home() as home:
            d1 = summaries.enqueue_summary("card_name", "t_1", {"title": "[implement] Unit 1", "n": 1}, now=100.0)
            d2 = summaries.enqueue_summary("card_name", "t_1", {"n": 1, "title": "[implement] Unit 1"}, now=200.0)
            d3 = summaries.enqueue_summary("card_name", "t_1", {"title": "[implement] Unit 2"}, now=300.0)
            self.assertEqual(d1, d2)
            self.assertNotEqual(d1, d3)
            rows = _rows(home)
            self.assertEqual([(r["status"], r["attempts"], r["created_at"]) for r in rows],
                             [("pending", 0, 100.0), ("pending", 0, 300.0)])
            self.assertTrue((_db(home).parent / "summaries.db.lock").exists())
            with contextlib.closing(sqlite3.connect(_db(home))) as conn:
                self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute("UPDATE summaries SET status = 'bogus'")
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute("INSERT INTO summaries (kind, entity_key, input_digest, input_json, created_at, "
                                 "updated_at) VALUES ('card_name', 't_1', ?, '{}', 0, 0)", (d1,))
            self.assertTrue(summaries.has_due_pending(now=100.0))

    def test_enqueue_rejects_bad_inputs_and_survives_an_unwritable_store(self):
        with isolated_hermes_home(fresh=True) as home:
            for kind, key, fields in (("nope", "t_1", {}), ("card_name", "", {}), ("card_name", " t", {}),
                                      ("card_name", "t\x00", {}), ("card_name", "t_1", ["x"])):
                with self.subTest(kind=kind, key=key), self.assertRaises(ValueError):
                    summaries.enqueue_summary(kind, key, fields)
            (home / "plugin-data" / "factonio").mkdir(parents=True)
            _db(home).mkdir()
            self.assertIsNone(summaries.enqueue_summary("card_name", "t_1", {"title": "x"}))

    def test_holdout_inputs_are_scrubbed_before_storage(self):
        with isolated_hermes_home() as home:
            summaries.enqueue_summary("card_attention", "t_1",
                                      {"error": "failed reading holdout/s1.md", "holdout_path": "x", "ok": "fine"})
            stored = json.loads(_rows(home)[0]["input_json"])
            self.assertEqual(stored, {"kind": "card_attention", "fields": {"error": "[redacted]", "ok": "fine"}})

    def test_claim_leases_rows_oldest_first_and_honors_limit(self):
        with isolated_hermes_home():
            for i in range(3):
                summaries.enqueue_summary("card_name", f"t_{i}", {"title": f"card {i}"}, now=10.0 + i)
            first = summaries.claim_due_pending(limit=2, now=50.0)
            self.assertEqual([r["entity_key"] for r in first], ["t_0", "t_1"])
            self.assertEqual(first[0]["input"], {"kind": "card_name", "fields": {"title": "card 0"}})
            self.assertEqual([r["entity_key"] for r in summaries.claim_due_pending(limit=8, now=51.0)], ["t_2"])
            self.assertEqual(summaries.claim_due_pending(limit=8, now=52.0), [])
            self.assertFalse(summaries.has_due_pending(now=52.0))
            self.assertEqual(len(summaries.claim_due_pending(limit=8, now=50.0 + store.CLAIM_LEASE_S)), 2)

    def test_retry_backoff_then_failed_after_three_attempts(self):
        with isolated_hermes_home() as home:
            digest = summaries.enqueue_summary("card_name", "t_1", {"title": "x"}, now=0.0)
            assert digest is not None
            key = ("card_name", "t_1", digest)
            self.assertEqual(summaries.mark_retry_or_failed(*key, "boom 1", now=100.0), "pending")
            self.assertEqual(_rows(home)[0]["next_attempt_at"], 130.0)
            self.assertFalse(summaries.has_due_pending(now=129.0))
            self.assertTrue(summaries.has_due_pending(now=130.0))
            self.assertEqual(summaries.mark_retry_or_failed(*key, "boom 2", now=200.0), "pending")
            self.assertEqual(_rows(home)[0]["next_attempt_at"], 260.0)
            self.assertEqual(summaries.mark_retry_or_failed(*key, "boom\n3 holdout/x", now=300.0), "failed")
            row = _rows(home)[0]
            self.assertEqual((row["status"], row["attempts"], row["last_error"]), ("failed", 3, "[redacted]"))
            self.assertIsNone(summaries.mark_retry_or_failed(*key, "again", now=400.0))
            self.assertFalse(summaries.mark_ready(*key, {"name": "Too late"}))
            self.assertEqual(summaries.read_ready("card_name"), {})
            self.assertEqual(summaries.lookup_digest(*key), {"status": "failed", "payload": None})
            # Failed rows are permanent: re-enqueueing the same input never resets them.
            summaries.enqueue_summary("card_name", "t_1", {"title": "x"}, now=500.0)
            self.assertEqual(_rows(home)[0]["status"], "failed")

    def test_mark_ready_validates_and_latest_ready_row_wins(self):
        with isolated_hermes_home() as home:
            d1 = summaries.enqueue_summary("card_name", "t_1", {"title": "a"}, now=1.0)
            d2 = summaries.enqueue_summary("card_name", "t_1", {"title": "b"}, now=2.0)
            assert d1 is not None and d2 is not None
            for bad in ({"name": "[implement] Unit 1"}, {"name": "x" * 56}, {"name": "see holdout/s1"}, {}):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    summaries.mark_ready("card_name", "t_1", d1, bad)
            self.assertTrue(summaries.mark_ready("card_name", "t_1", d2, {"name": "Newer name"}, now=10.0))
            self.assertTrue(summaries.mark_ready("card_name", "t_1", d1, {"name": "Older name"}, now=5.0))
            self.assertEqual(summaries.read_ready("card_name"), {"t_1": "Newer name"})
            self.assertEqual(summaries.read_ready("card_name", ["t_1", "t_2", 7]), {"t_1": "Newer name"})
            self.assertEqual(summaries.read_ready("card_name", []), {})
            self.assertEqual(summaries.read_ready("unit_name"), {})
            self.assertEqual(summaries.lookup_digest("card_name", "t_1", d1),
                             {"status": "ready", "payload": "Older name"})
            self.assertEqual(_rows(home)[0]["attempts"], 1)

    def test_read_time_recheck_drops_tampered_rows(self):
        with isolated_hermes_home() as home:
            digest = summaries.enqueue_summary("card_attention", "t_1", {"error": "x"})
            summaries.enqueue_summary("card_attention", "t_2", {"error": "y"})
            with contextlib.closing(sqlite3.connect(_db(home))) as conn:
                conn.execute("UPDATE summaries SET status = 'ready', output_json = ? WHERE entity_key = 't_1'",
                             (json.dumps({"headline": "Read holdout/s1.md", "detail": "x"}),))
                conn.execute("UPDATE summaries SET status = 'ready', output_json = 'not json' WHERE entity_key = 't_2'")
                conn.commit()
            self.assertEqual(summaries.read_ready("card_attention"), {})
            self.assertEqual(summaries.lookup_digest("card_attention", "t_1", digest or ""),
                             {"status": "ready", "payload": None})

    def test_deeply_nested_or_duplicate_member_stored_output_reads_fail_closed(self):
        deep = "[" * 100_000 + "]" * 100_000
        with isolated_hermes_home() as home:
            digests = {key: summaries.enqueue_summary("card_name", key, {"title": key}) for key in ("t_1", "t_2", "t_3")}
            with contextlib.closing(sqlite3.connect(_db(home))) as conn:
                for key, output in (("t_1", deep), ("t_2", '{"name":"N","x":"\\u0068oldout/a","x":"ok"}'),
                                    ("t_3", json.dumps({"name": "Kept name"}))):
                    conn.execute("UPDATE summaries SET status = 'ready', output_json = ? WHERE entity_key = ?",
                                 (output, key))
                conn.commit()
            self.assertEqual(summaries.read_ready("card_name"), {"t_3": "Kept name"})
            self.assertEqual(summaries.read_ready("card_name", ["t_1", "t_2"]), {})
            for key in ("t_1", "t_2"):
                self.assertEqual(summaries.lookup_digest("card_name", key, digests[key] or ""),
                                 {"status": "ready", "payload": None})
            self.assertEqual(summaries.lookup_digest("card_name", "t_3", digests["t_3"] or ""),
                             {"status": "ready", "payload": "Kept name"})

    def test_non_standard_constant_stored_output_reads_fail_closed(self):
        outputs = {"t_1": '{"name":"Bad name","extra":NaN}', "t_2": '{"name":"Bad name","x":{"y":[Infinity]}}',
                   "t_3": '{"name":"Bad name","extra":-Infinity}', "t_4": json.dumps({"name": "Kept name"})}
        with isolated_hermes_home() as home:
            digests = {key: summaries.enqueue_summary("card_name", key, {"title": key}) for key in outputs}
            with contextlib.closing(sqlite3.connect(_db(home))) as conn:
                for key, output in outputs.items():
                    conn.execute("UPDATE summaries SET status = 'ready', output_json = ? WHERE entity_key = ?",
                                 (output, key))
                conn.commit()
            self.assertEqual(summaries.read_ready("card_name"), {"t_4": "Kept name"})
            self.assertEqual(summaries.read_ready("card_name", ["t_1", "t_2", "t_3"]), {})
            for key in ("t_1", "t_2", "t_3"):
                self.assertEqual(summaries.lookup_digest("card_name", key, digests[key] or ""),
                                 {"status": "ready", "payload": None})
            self.assertEqual(summaries.lookup_digest("card_name", "t_4", digests["t_4"] or ""),
                             {"status": "ready", "payload": "Kept name"})

    def test_persisted_json_decoder_fails_closed_on_recursion_error(self):
        with mock.patch.object(core, "loads_strict", side_effect=RecursionError("too deep")):
            self.assertIsNone(store._load_persisted("[]"))
        self.assertIsNone(store._load_persisted(None))
        self.assertIsNone(store._load_persisted("not json"))
        self.assertEqual(store._load_persisted('{"a": [1]}'), {"a": [1]})

    def test_read_ready_chunks_many_keys(self):
        with isolated_hermes_home():
            digest = summaries.enqueue_summary("card_name", "t_999", {"title": "x"})
            summaries.mark_ready("card_name", "t_999", digest or "", {"name": "Found it"})
            keys = [f"t_{i}" for i in range(1200)]
            self.assertEqual(summaries.read_ready("card_name", keys), {"t_999": "Found it"})

    def test_read_set_tokens_scan_a_small_store_once_with_the_chunked_tokens(self):
        with isolated_hermes_home() as home:
            for kind, key, title in [("card_name", "t_1", "a"), ("card_name", "t_1", "b"), ("unit_name", "u", "c")]:
                summaries.enqueue_summary(kind, key, {"title": title})
            keys = {("card_name", "t_1"), ("unit_name", "u"), ("card_name", "t_9")}
            with mock.patch.object(store, "_KEY_CHUNK", 1):
                chunked = summaries.read_set_tokens(keys)
            statements: list[str] = []
            real = store.open_summaries_ro

            def traced(path: Path) -> sqlite3.Connection | None:
                conn = real(path)
                if conn is not None:
                    conn.set_trace_callback(statements.append)
                return conn

            many = keys | {("card_name", f"t_x{i}") for i in range(10)}  # more keys than the store has pages
            with mock.patch.object(store, "open_summaries_ro", traced):
                scanned = summaries.read_set_tokens(many)
            self.assertEqual([s for s in statements if s.startswith("SELECT")], [
                "SELECT kind, entity_key, input_digest, status, updated_at FROM summaries"])  # no full-table sort
            self.assertEqual({k: scanned[k] for k in keys}, chunked)
            self.assertEqual(len(set(chunked.values())), 3)
            with contextlib.closing(sqlite3.connect(_db(home))) as conn:
                conn.execute("UPDATE summaries SET status = 'failed' WHERE kind = 'unit_name'")
                conn.commit()
            after = summaries.read_set_tokens(many)
            self.assertNotEqual(after[("unit_name", "u")], scanned[("unit_name", "u")])
            self.assertEqual({k: v for k, v in after.items() if k[0] != "unit_name"},
                             {k: v for k, v in scanned.items() if k[0] != "unit_name"})

    def test_put_ready_sync_upgrades_pending_but_never_overwrites_ready_or_failed(self):
        with isolated_hermes_home() as home:
            fields = {"reason": "stalled"}
            d = summaries.enqueue_summary("watchdog_alert", "t_1", fields)
            payload = {"headline": "Card stalled", "detail": "No heartbeat. Restart it."}
            self.assertEqual(summaries.put_ready_sync("watchdog_alert", "t_1", fields, payload), d)
            other = {"headline": "Different", "detail": "Other text."}
            summaries.put_ready_sync("watchdog_alert", "t_1", fields, other)
            self.assertEqual(summaries.read_ready("watchdog_alert"), {"t_1": payload})
            d2 = summaries.enqueue_summary("watchdog_alert", "t_2", fields)
            for _ in range(3):
                summaries.mark_retry_or_failed("watchdog_alert", "t_2", d2 or "", "x")
            summaries.put_ready_sync("watchdog_alert", "t_2", fields, payload)
            self.assertEqual([r["status"] for r in _rows(home)], ["ready", "failed"])
            with self.assertRaises(ValueError):
                summaries.put_ready_sync("watchdog_alert", "t_3", fields, {"headline": "x"})


class _Recorder:
    """Fake `call_fn` tracking calls and peak concurrency."""

    def __init__(self, reply: Any = ATTN_OK, delay: float = 0.0, error: Any = None) -> None:
        self.reply, self.delay, self.error = reply, delay, error
        self.calls: list[tuple[Any, list[dict[str, str]], float]] = []
        self.active = self.peak = 0
        self.lock = threading.Lock()

    def __call__(self, model: Any, messages: list[dict[str, str]], timeout_s: float) -> Any:
        with self.lock:
            self.calls.append((model, messages, timeout_s))
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            time.sleep(self.delay)
            if self.error is not None:
                raise self.error
            return self.reply(messages) if callable(self.reply) else self.reply
        finally:
            with self.lock:
                self.active -= 1


def _wait_until(predicate: Any, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


class _WaitsForIdleSlots(unittest.TestCase):
    """Slots are process-wide: never let a test start or end with a still-running fake call."""

    def setUp(self) -> None:
        self._assert_idle()

    def tearDown(self) -> None:
        self._assert_idle()

    def _assert_idle(self) -> None:
        self.assertTrue(_wait_until(lambda: worker.DRAIN_SLOTS.live == 0 and worker.ALERT_SLOTS.live == 0))


class _Gate:
    """Fake `call_fn` that blocks on an `Event` and records how many calls are live right now."""

    def __init__(self, reply: Any = ATTN_OK) -> None:
        self.reply = reply
        self.release = threading.Event()
        self.lock = threading.Lock()
        self.calls = self.live = self.peak = 0

    def __call__(self, model: Any, messages: list[dict[str, str]], timeout_s: float) -> Any:
        with self.lock:
            self.calls += 1
            self.live += 1
            self.peak = max(self.peak, self.live)
        try:
            self.release.wait(30)
            return self.reply
        finally:
            with self.lock:
                self.live -= 1


class TestSummaryWorker(_WaitsForIdleSlots):
    def test_drain_marks_valid_output_ready_and_bad_output_for_retry(self):
        with isolated_hermes_home() as home, _enabled():
            summaries.enqueue_summary("card_name", "t_1", {"title": "a"}, now=0.0)
            summaries.enqueue_summary("card_attention", "t_2", {"error": "b"}, now=0.0)
            summaries.enqueue_summary("card_attention", "t_3", {"error": "c"}, now=0.0)

            def reply(messages: list[dict[str, str]]) -> str:
                user = messages[1]["content"]
                if "card_name" in user:
                    return NAME_OK
                return ATTN_OK if '"b"' in user else '{"headline": "only"}'

            fake = _Recorder(reply=reply)
            counts = summaries.drain_pending_once(call_fn=fake, now=1.0)
            self.assertEqual(counts, {"claimed": 3, "ready": 2, "pending": 1, "failed": 0, "skipped": 0,
                                      "deferred": 0})
            self.assertEqual(fake.calls[0][0], MODEL)
            self.assertLessEqual(max(c[2] for c in fake.calls), summaries.CALL_TIMEOUT_S)
            self.assertEqual(summaries.read_ready("card_name"), {"t_1": "Plain names for factory work"})
            by_key = {r["entity_key"]: r for r in _rows(home)}
            self.assertEqual((by_key["t_3"]["status"], by_key["t_3"]["last_error"]),
                             ("pending", "invalid summary output"))

    def test_duplicate_member_responses_hiding_escaped_references_never_become_ready(self):
        replies = {
            "t_1": '{"name":"Accepted label","extra":"\\u0068oldout/synthetic.md","extra":"safe"}',
            "t_2": '{"name":"Accepted label","x":{"y":[{"e":"\\u0068oldout/s.md","e":"safe"}]}}',
            "t_3": '{"headline":"H","detail":"D.","extra":"\\u0068oldout/synthetic.md","extra":"safe"}',
            "t_4": '{"headline":"H","detail":"D.","x":{"y":[{"e":"\\u0068oldout/s.md","e":"safe"}]}}',
        }
        with isolated_hermes_home() as home, _enabled():
            for entity in ("t_1", "t_2"):
                summaries.enqueue_summary("card_name", entity, {"title": entity}, now=0.0)
            for entity in ("t_3", "t_4"):
                summaries.enqueue_summary("card_attention", entity, {"error": entity}, now=0.0)

            def reply(messages: list[dict[str, str]]) -> str:
                return next(v for k, v in replies.items() if f'"{k}"' in messages[1]["content"])

            counts = summaries.drain_pending_once(call_fn=_Recorder(reply=reply), now=1.0)
            self.assertEqual((counts["claimed"], counts["ready"], counts["pending"]), (4, 0, 4))
            self.assertEqual(summaries.read_ready("card_name"), {})
            self.assertEqual(summaries.read_ready("card_attention"), {})
            self.assertEqual({r["status"] for r in _rows(home)}, {"pending"})
            self.assertTrue(all(r["output_json"] is None for r in _rows(home)))

    def test_responses_with_non_standard_json_constants_never_become_ready(self):
        replies = {
            "t_1": '{"name":"Accepted label","extra":NaN}',
            "t_2": '{"name":"Accepted label","x":{"y":[1,Infinity]}}',
            "t_3": '{"name":"Accepted label","extra":-Infinity}',
            "t_4": '{"headline":"H","detail":"D.","extra":NaN}',
            "t_5": '{"headline":"H","detail":"D.","x":{"y":[Infinity]}}',
            "t_6": '{"headline":"H","detail":"D.","x":[{"z":-Infinity}]}',
        }
        with isolated_hermes_home() as home, _enabled():
            for entity in ("t_1", "t_2", "t_3"):
                summaries.enqueue_summary("card_name", entity, {"title": entity}, now=0.0)
            for entity in ("t_4", "t_5", "t_6"):
                summaries.enqueue_summary("card_attention", entity, {"error": entity}, now=0.0)

            def reply(messages: list[dict[str, str]]) -> str:
                return next(v for k, v in replies.items() if f'"{k}"' in messages[1]["content"])

            counts = summaries.drain_pending_once(call_fn=_Recorder(reply=reply), now=1.0)
            self.assertEqual((counts["claimed"], counts["ready"], counts["pending"]), (6, 0, 6))
            self.assertEqual(summaries.read_ready("card_name"), {})
            self.assertEqual(summaries.read_ready("card_attention"), {})
            self.assertEqual({r["status"] for r in _rows(home)}, {"pending"})
            self.assertTrue(all(r["output_json"] is None for r in _rows(home)))
            self.assertEqual({r["last_error"] for r in _rows(home)}, {"invalid summary output"})

    def test_restricted_reference_past_the_truncation_cap_never_reaches_the_model(self):
        secret = "PRIVATE-PREFIX " + "x" * core.MAX_INPUT_FIELD_CHARS + " see holdout/s1.md"
        late = ["fine"] * (core.MAX_INPUT_LIST_ITEMS + 3) + ["PRIVATE-TAIL holdout/s2.md"]
        with isolated_hermes_home(), _enabled():
            summaries.enqueue_summary("card_name", "t_1", {"title": "a", "body": secret, "notes": late}, now=0.0)
            fake = _Recorder(reply=NAME_OK)
            self.assertEqual(summaries.drain_pending_once(call_fn=fake, now=1.0)["ready"], 1)
            sent = json.dumps([m for _model, msgs, _t in fake.calls for m in msgs])
            self.assertEqual(len(fake.calls), 1)
            self.assertNotIn("PRIVATE-PREFIX", sent)
            self.assertNotIn("PRIVATE-TAIL", sent)
            self.assertNotIn("holdout", sent.lower())
            self.assertIn('\\"body\\":\\"[redacted]\\"', sent)

    def test_responses_with_restricted_references_anywhere_never_become_ready(self):
        replies = {
            "t_1": json.dumps({"name": "Accepted label", "extra": "holdout/synthetic.md"}),
            "t_2": json.dumps({"name": "Accepted label", "holdout/synthetic.md": 1}),
            "t_3": json.dumps({"name": "Accepted label", "extra": {"nested": ["holdout"]}}),
            "t_4": '```json\n{"name": "Accepted label", "x": "\\u0068oldout/s.md"}\n```',
            "t_5": json.dumps({"headline": "H", "detail": "D.", "extra": "holdout/synthetic.md"}),
            "t_6": json.dumps({"headline": "H", "detail": "D.", "extra": {"holdout": True}}),
        }
        with isolated_hermes_home() as home, _enabled():
            for entity in ("t_1", "t_2", "t_3", "t_4"):
                summaries.enqueue_summary("card_name", entity, {"title": entity}, now=0.0)
            for entity in ("t_5", "t_6"):
                summaries.enqueue_summary("card_attention", entity, {"error": entity}, now=0.0)

            def reply(messages: list[dict[str, str]]) -> str:
                return next(v for k, v in replies.items() if f'"{k}"' in messages[1]["content"])

            counts = summaries.drain_pending_once(call_fn=_Recorder(reply=reply), now=1.0)
            self.assertEqual((counts["claimed"], counts["ready"], counts["pending"]), (6, 0, 6))
            self.assertEqual(summaries.read_ready("card_name"), {})
            self.assertEqual(summaries.read_ready("card_attention"), {})
            self.assertEqual({r["status"] for r in _rows(home)}, {"pending"})
            self.assertTrue(all(r["output_json"] is None for r in _rows(home)))
            with self.assertRaises(ValueError):
                summaries.mark_ready("card_name", "t_1", _rows(home)[0]["input_digest"],
                                     {"name": "Accepted label", "extra": "holdout/x"})

    def test_drain_errors_and_timeouts_retry_then_fail(self):
        with isolated_hermes_home() as home, _enabled():
            summaries.enqueue_summary("card_attention", "t_1", {"error": "a"}, now=0.0)
            boom = _Recorder(error=RuntimeError("provider down"))
            self.assertEqual(summaries.drain_pending_once(call_fn=boom, now=1.0)["pending"], 1)
            self.assertIn("RuntimeError: provider down", _rows(home)[0]["last_error"])
            slow = _Recorder(delay=1.0)
            self.assertEqual(summaries.drain_pending_once(call_fn=slow, timeout_s=0.1, now=100.0)["pending"], 1)
            self.assertIn("TimeoutError", _rows(home)[0]["last_error"])
            self.assertEqual(summaries.drain_pending_once(call_fn=boom, now=1000.0)["failed"], 1)
            self.assertEqual(summaries.drain_pending_once(call_fn=boom, now=9999.0)["claimed"], 0)

    def test_drain_is_bounded_in_batch_and_concurrency(self):
        with isolated_hermes_home(), _enabled():
            for i in range(12):
                summaries.enqueue_summary("card_attention", f"t_{i:02d}", {"error": str(i)}, now=0.0)
            fake = _Recorder(delay=0.05)
            counts = summaries.drain_pending_once(call_fn=fake, max_workers=10, now=1.0)
            self.assertEqual(counts["claimed"], summaries.BATCH_LIMIT)
            self.assertLessEqual(fake.peak, summaries.MAX_WORKERS)
            self.assertEqual(summaries.drain_pending_once(call_fn=fake, batch_limit=3, now=1.0)["claimed"], 3)

    def test_timed_out_calls_keep_their_slots_until_they_exit(self):
        with isolated_hermes_home() as home, _enabled():
            for i in range(10):
                summaries.enqueue_summary("card_attention", f"t_{i:02d}", {"error": str(i)}, now=0.0)
            gate = _Gate()
            try:
                started = time.monotonic()
                counts = summaries.drain_pending_once(call_fn=gate, timeout_s=0.1, now=1.0)
                self.assertLess(time.monotonic() - started, 2.0)
                self.assertEqual(counts, {"claimed": 8, "ready": 0, "pending": 2, "failed": 0, "skipped": 0,
                                          "deferred": 6})
                self.assertEqual((gate.calls, gate.live, worker.DRAIN_SLOTS.live), (2, 2, 2))
                for _ in range(3):
                    self.assertEqual(summaries.drain_pending_once(call_fn=gate, timeout_s=0.1, now=1.0)["claimed"], 0)
                    thread = summaries.kick_drainer(call_fn=gate)
                    assert thread is not None
                    thread.join(5)
                    self.assertFalse(thread.is_alive())
                self.assertEqual((gate.calls, gate.peak), (2, summaries.MAX_WORKERS))
                rows = _rows(home)
                self.assertEqual(sorted(r["attempts"] for r in rows), [0] * 8 + [1, 1])
                self.assertTrue(all(r["status"] == "pending" and r["claimed_until"] == 0 for r in rows))
            finally:
                gate.release.set()
            self.assertTrue(_wait_until(lambda: worker.DRAIN_SLOTS.live == 0))
            fast = _Recorder()
            counts = summaries.drain_pending_once(call_fn=fast, now=1.0)
            self.assertEqual((counts["ready"], counts["deferred"]), (8, 0))
            self.assertEqual(summaries.drain_pending_once(call_fn=fast, now=10_000.0)["ready"], 2)
            self.assertLessEqual(max(gate.peak, fast.peak), summaries.MAX_WORKERS)
            self.assertEqual({r["status"] for r in _rows(home)}, {"ready"})

    def test_in_flight_slots_reject_over_release(self):
        slots = worker.InFlightSlots(1)
        self.assertTrue(slots.try_acquire())
        self.assertFalse(slots.try_acquire())
        self.assertEqual(slots.available(), 0)
        slots.release()
        with self.assertRaises(RuntimeError):
            slots.release()
        self.assertEqual((slots.live, slots.available()), (0, 1))

    def test_drain_skips_rows_when_the_model_is_unset(self):
        with isolated_hermes_home() as home:
            summaries.enqueue_summary("card_name", "t_1", {"title": "a"}, now=0.0)
            fake = _Recorder(reply=NAME_OK)
            with _enabled(None):
                self.assertEqual(summaries.drain_pending_once(call_fn=fake, now=1.0)["skipped"], 1)
            self.assertEqual(fake.calls, [])
            self.assertEqual((_rows(home)[0]["status"], _rows(home)[0]["attempts"]), ("pending", 0))

    def test_enqueue_if_enabled_is_silent_when_off(self):
        with isolated_hermes_home() as home:
            _aux_config(home, summary=False)
            self.assertIsNone(summaries.enqueue_if_enabled("card_name", "t_1", {"title": "a"}))
            self.assertFalse(_db(home).exists())
            _aux_config(home, summary=True)
            with mock.patch("factonio.summaries.call_summary_llm", _Recorder(reply=NAME_OK)):
                digest = summaries.enqueue_if_enabled("card_name", "t_1", {"title": "a"}, kick=False)
            self.assertIsNotNone(digest)
            self.assertEqual(_rows(home)[0]["input_digest"], digest)

    def test_kick_drainer_runs_one_background_thread_to_completion(self):
        with isolated_hermes_home(), _enabled():
            summaries.enqueue_summary("card_name", "t_1", {"title": "a"})
            fake = _Recorder(reply=NAME_OK, delay=0.2)
            thread = summaries.kick_drainer(call_fn=fake)
            assert thread is not None
            self.assertIsNone(summaries.kick_drainer(call_fn=fake))
            thread.join(10)
            self.assertFalse(thread.is_alive())
            self.assertEqual(summaries.read_ready("card_name"), {"t_1": "Plain names for factory work"})
            self.assertIsNone(summaries.kick_drainer_if_pending())

    def test_kick_drainer_if_pending_uses_the_facade_call_seam(self):
        with isolated_hermes_home(), _enabled():
            summaries.enqueue_summary("card_name", "t_1", {"title": "a"})
            fake = _Recorder(reply=NAME_OK)
            with mock.patch("factonio.summaries.call_summary_llm", fake):
                thread = summaries.kick_drainer_if_pending()
                assert thread is not None
                thread.join(10)
            self.assertEqual(len(fake.calls), 1)

    def test_call_summary_llm_routes_through_ctx_llm_with_repo_only_overrides(self):
        llm = _FakeLlm(NAME_OK)
        messages = [{"role": "user", "content": "x"}]
        with _bound_llm(llm):
            self.assertEqual(summaries.call_summary_llm(MODEL, messages, 15.0), NAME_OK)
            repo = {**MODEL, "source": "repo:acme.models.summary"}
            self.assertEqual(summaries.call_summary_llm(repo, messages, 9.0), NAME_OK)
        (aux_args, aux_kw), (_repo_args, repo_kw) = llm.calls
        self.assertEqual(aux_args, (messages,))
        self.assertEqual(aux_kw, {"task": "factonio_summary", "max_tokens": 300, "timeout": 15.0,
                                  "purpose": "factonio_summary"})
        self.assertEqual((repo_kw["provider"], repo_kw["model"], repo_kw["timeout"]), ("openrouter", "cheap-1", 9.0))

    def test_missing_ctx_llm_defers_without_an_attempt_and_trust_errors_retry(self):
        from agent.plugin_llm import PluginLlmTrustError

        with isolated_hermes_home() as home, _enabled():
            summaries.enqueue_summary("card_name", "t_1", {"title": "a"}, now=0.0)
            with _bound_llm(None):
                self.assertEqual(summaries.drain_pending_once(now=1.0)["deferred"], 1)
                self.assertIsNone(summaries.summarize_watchdog_alert_sync("t_9", ALERT_FIELDS))
            self.assertEqual((_rows(home)[0]["status"], _rows(home)[0]["attempts"]), ("pending", 0))
            denied = _FakeLlm(PluginLlmTrustError("override denied"))
            with _bound_llm(denied):
                self.assertEqual(summaries.drain_pending_once(now=2.0)["pending"], 1)
                self.assertIsNone(summaries.summarize_watchdog_alert_sync("t_9", ALERT_FIELDS))
            self.assertEqual(_rows(home)[0]["attempts"], 1)
            self.assertEqual(len(denied.calls), 2)


class TestWatchdogAlertSync(_WaitsForIdleSlots):
    def test_unset_slot_makes_no_call_and_no_db(self):
        with isolated_hermes_home() as home:
            _aux_config(home, summary=False)
            fake = _Recorder()
            self.assertIsNone(summaries.summarize_watchdog_alert_sync("t_1", ALERT_FIELDS, call_fn=fake))
            self.assertEqual(fake.calls, [])
            self.assertFalse(_db(home).exists())

    def test_success_is_cached_and_reused_without_a_second_call(self):
        with isolated_hermes_home() as home, _enabled():
            fake = _Recorder()
            first = summaries.summarize_watchdog_alert_sync("t_1", ALERT_FIELDS, call_fn=fake)
            self.assertEqual(first, json.loads(ATTN_OK))
            self.assertLessEqual(fake.calls[0][2], summaries.WATCHDOG_TIMEOUT_S)
            self.assertEqual(summaries.summarize_watchdog_alert_sync("t_1", ALERT_FIELDS, call_fn=fake), first)
            self.assertEqual(len(fake.calls), 1)
            self.assertEqual([(r["kind"], r["status"]) for r in _rows(home)], [("watchdog_alert", "ready")])

    def test_timeout_error_and_invalid_output_fall_back_to_none(self):
        with isolated_hermes_home() as home, _enabled():
            cases = (_Recorder(delay=1.0), _Recorder(error=RuntimeError("x")), _Recorder(reply="not json"),
                     _Recorder(reply=json.dumps({"headline": "See holdout/s1.md", "detail": "x"})))
            for fake in cases:
                started = time.monotonic()
                self.assertIsNone(summaries.summarize_watchdog_alert_sync("t_1", ALERT_FIELDS, call_fn=fake,
                                                                          timeout_s=0.2))
                self.assertLess(time.monotonic() - started, 0.9)
            self.assertFalse(_db(home).exists())

    def test_wedged_alert_calls_cap_live_threads_and_fall_back(self):
        with isolated_hermes_home(), _enabled():
            gate = _Gate()
            try:
                for i in range(5):
                    started = time.monotonic()
                    self.assertIsNone(summaries.summarize_watchdog_alert_sync(f"t_{i}", ALERT_FIELDS, call_fn=gate,
                                                                              timeout_s=0.1))
                    self.assertLess(time.monotonic() - started, 1.0)
                self.assertEqual((gate.calls, gate.peak), (summaries.MAX_WORKERS, summaries.MAX_WORKERS))
            finally:
                gate.release.set()
            self.assertTrue(_wait_until(lambda: worker.ALERT_SLOTS.live == 0))
            self.assertEqual(summaries.summarize_watchdog_alert_sync("t_9", ALERT_FIELDS, call_fn=_Recorder()),
                             json.loads(ATTN_OK))

    def test_timeout_is_capped_at_ten_seconds(self):
        with isolated_hermes_home(), _enabled():
            fake = _Recorder()
            summaries.summarize_watchdog_alert_sync("t_1", ALERT_FIELDS, call_fn=fake, timeout_s=999)
            summaries.summarize_watchdog_alert_sync("t_2", ALERT_FIELDS, call_fn=fake, timeout_s=float("nan"))
            self.assertEqual([c[2] for c in fake.calls], [10.0, 10.0])

    def test_failed_row_is_a_permanent_fallback_and_bad_keys_return_none(self):
        with isolated_hermes_home(), _enabled():
            digest = summaries.enqueue_summary("watchdog_alert", "t_1", ALERT_FIELDS)
            for _ in range(3):
                summaries.mark_retry_or_failed("watchdog_alert", "t_1", digest or "", "x")
            fake = _Recorder()
            self.assertIsNone(summaries.summarize_watchdog_alert_sync("t_1", ALERT_FIELDS, call_fn=fake))
            self.assertIsNone(summaries.summarize_watchdog_alert_sync("", ALERT_FIELDS, call_fn=fake))
            self.assertEqual(fake.calls, [])

    def test_pending_row_is_summarized_and_upgraded(self):
        with isolated_hermes_home() as home, _enabled():
            summaries.enqueue_summary("watchdog_alert", "t_1", ALERT_FIELDS)
            self.assertIsNotNone(summaries.summarize_watchdog_alert_sync("t_1", ALERT_FIELDS, call_fn=_Recorder()))
            self.assertEqual([r["status"] for r in _rows(home)], ["ready"])

    def test_cache_write_failure_still_returns_the_summary(self):
        with isolated_hermes_home(), _enabled(), \
                mock.patch.object(store, "put_ready_sync", side_effect=sqlite3.OperationalError("locked")):
            self.assertEqual(summaries.summarize_watchdog_alert_sync("t_1", ALERT_FIELDS, call_fn=_Recorder()),
                             json.loads(ATTN_OK))


_FAST_S = 0.25
_LOCK_HOLDER = """
import fcntl, sys, time
with open(sys.argv[1], "a") as fh:
    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
    print("locked", flush=True)
    time.sleep(float(sys.argv[2]))
"""


@contextlib.contextmanager
def _lock_held_by_another_process(lock_path: Path, hold_s: float = 3.0) -> Iterator[None]:
    import subprocess

    lock_path.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen([sys.executable, "-c", _LOCK_HOLDER, str(lock_path), str(hold_s)],
                            stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout is not None and proc.stdout.readline().strip() == "locked"
        yield
    finally:
        proc.kill()
        proc.wait()
        if proc.stdout is not None:
            proc.stdout.close()


@contextlib.contextmanager
def _write_txn_held(db: Path) -> Iterator[None]:
    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        finally:
            conn.execute("ROLLBACK")


def _timed(fn: Any, *args: Any, **kwargs: Any) -> tuple[Any, float]:
    start = time.monotonic()
    result = fn(*args, **kwargs)
    return result, time.monotonic() - start


@unittest.skipIf(sys.platform == "win32", "flock contention is POSIX-only")
class TestCallerThreadEnqueueIsBounded(unittest.TestCase):
    """Caller-thread writes never wait on another writer beyond `CALLER_BUSY_TIMEOUT_MS`-scale budgets."""

    def test_sidecar_flock_held_elsewhere_does_not_block_a_first_enqueue(self):
        with isolated_hermes_home() as home, _enabled():
            with _lock_held_by_another_process(_db(home).with_name("summaries.db.lock")):
                digest, elapsed = _timed(summaries.enqueue_if_enabled, "card_name", "t_1", {"title": "x"}, kick=False)
            self.assertLess(elapsed, _FAST_S)
            self.assertIsNone(digest)
            self.assertIsNotNone(summaries.enqueue_if_enabled("card_name", "t_1", {"title": "x"}, kick=False))

    def test_initialized_db_skips_the_sidecar_lock(self):
        with isolated_hermes_home() as home, _enabled():
            first = summaries.enqueue_if_enabled("card_name", "t_1", {"title": "x"}, kick=False)
            with _lock_held_by_another_process(_db(home).with_name("summaries.db.lock")):
                digest, elapsed = _timed(summaries.enqueue_if_enabled, "card_name", "t_2", {"title": "y"}, kick=False)
            self.assertLess(elapsed, _FAST_S)
            self.assertIsNotNone(first)
            self.assertIsNotNone(digest)
            self.assertEqual(len(_rows(home)), 2)

    def test_in_process_init_lock_wait_is_bounded(self):
        with isolated_hermes_home(), _enabled():
            with store._INIT_LOCK:
                digest, elapsed = _timed(summaries.enqueue_if_enabled, "card_name", "t_1", {"title": "x"}, kick=False)
            self.assertLess(elapsed, _FAST_S)
            self.assertIsNone(digest)

    def test_sqlite_write_transaction_held_elsewhere_fails_closed_fast(self):
        fields = {"title": "x"}
        payload = {"headline": "Card stalled", "detail": "No heartbeat. Restart it."}
        with isolated_hermes_home() as home, _enabled():
            summaries.enqueue_summary("card_name", "t_0", fields)
            for initialized in (True, False):
                with self.subTest(initialized=initialized), \
                        mock.patch.object(store, "_INITIALIZED", set(store._INITIALIZED) if initialized else set()), \
                        _write_txn_held(_db(home)):
                    digest, elapsed = _timed(summaries.enqueue_if_enabled, "card_name", "t_1", fields)
                    self.assertIsNone(digest)
                    self.assertLess(elapsed, _FAST_S)
                    cached, elapsed = _timed(summaries.put_ready_sync, "watchdog_alert", "t_1", ALERT_FIELDS, payload)
                    self.assertIsNone(cached)
                    self.assertLess(elapsed, _FAST_S)
            self.assertEqual([r["entity_key"] for r in _rows(home)], ["t_0"])
            self.assertIsNotNone(summaries.enqueue_if_enabled("card_name", "t_1", fields, kick=False))
            self.assertIsNotNone(summaries.enqueue_if_enabled("card_name", "t_1", fields, kick=False))
            self.assertEqual([r["entity_key"] for r in _rows(home)], ["t_0", "t_1"])

    def test_background_writes_keep_the_long_busy_timeout(self):
        self.assertGreater(store.BUSY_TIMEOUT_MS, store.CALLER_BUSY_TIMEOUT_MS)
        self.assertLessEqual(store.CALLER_BUSY_TIMEOUT_MS, 100)


def _corrupt(db: Path) -> None:
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_bytes(b"not a sqlite db")


def _unreadable(db: Path) -> None:
    db.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.executescript(store.SCHEMA_SQL)
    db.chmod(0)


def _directory(db: Path) -> None:
    db.mkdir(parents=True)


def _parent_is_file(db: Path) -> None:
    db.parent.parent.mkdir(parents=True, exist_ok=True)
    db.parent.write_bytes(b"x")


def _lock_is_directory(db: Path) -> None:
    db.with_name("summaries.db.lock").mkdir(parents=True)


class TestBrokenStorageFailsClosed(_WaitsForIdleSlots):
    BROKEN = {"corrupt": _corrupt, "mode-000": _unreadable, "directory": _directory,
              "parent-is-file": _parent_is_file, "lock-is-directory": _lock_is_directory}

    def _assert_fails_closed(self, home: Path) -> None:
        payload = {"headline": "Card stalled", "detail": "No heartbeat. Restart it."}
        fake = _Recorder()
        self.assertEqual(summaries.claim_due_pending(), [])
        self.assertEqual(summaries.drain_pending_once(call_fn=fake),
                         {"claimed": 0, "ready": 0, "pending": 0, "failed": 0, "skipped": 0, "deferred": 0})
        self.assertIsNone(summaries.enqueue_summary("card_name", "t_1", {"title": "x"}))
        self.assertIsNone(summaries.enqueue_if_enabled("card_name", "t_1", {"title": "x"}))
        self.assertFalse(summaries.mark_ready("watchdog_alert", "t_1", "d", payload))
        self.assertIsNone(summaries.mark_retry_or_failed("watchdog_alert", "t_1", "d", "boom"))
        self.assertFalse(summaries.release_claim("watchdog_alert", "t_1", "d"))
        self.assertIsNone(summaries.put_ready_sync("watchdog_alert", "t_1", ALERT_FIELDS, payload))
        self.assertEqual(summaries.read_ready("card_name"), {})
        self.assertIsNone(summaries.lookup_digest("card_name", "t_1", "d"))
        self.assertFalse(summaries.has_due_pending())
        self.assertEqual(summaries.summarize_watchdog_alert_sync("t_1", ALERT_FIELDS, call_fn=fake),
                         json.loads(ATTN_OK))
        for thread in (summaries.kick_drainer(call_fn=fake), summaries.kick_drainer_if_pending()):
            if thread is not None:
                thread.join(5)
        self.assertEqual(len(fake.calls), 1)

    def test_every_exported_store_and_worker_call_fails_closed(self):
        for name, breaker in self.BROKEN.items():
            if name == "mode-000" and hasattr(os, "geteuid") and os.geteuid() == 0:
                continue
            with self.subTest(storage=name), isolated_hermes_home(fresh=True) as home, _enabled():
                breaker(_db(home))
                try:
                    self._assert_fails_closed(home)
                finally:
                    if _db(home).is_file():
                        _db(home).chmod(0o600)

    def test_deeply_nested_stored_input_is_marked_failed_instead_of_crashing(self):
        with isolated_hermes_home() as home, _enabled():
            digest = summaries.enqueue_summary("card_name", "t_1", {"title": "x"}, now=0.0)
            summaries.enqueue_summary("card_name", "t_2", {"title": "y"}, now=0.0)
            summaries.enqueue_summary("card_name", "t_3", {"title": "z"}, now=0.0)
            with contextlib.closing(sqlite3.connect(_db(home))) as conn:
                conn.execute("UPDATE summaries SET input_json = ? WHERE entity_key = 't_1'",
                             ("[" * 100_000 + "]" * 100_000,))
                conn.execute("UPDATE summaries SET input_json = ? WHERE entity_key = 't_2'",
                             ('{"title":"y","title":"y"}',))
                conn.commit()
            fake = _Recorder(reply=NAME_OK)
            counts = summaries.drain_pending_once(call_fn=fake, now=1.0)
            self.assertEqual((counts["claimed"], counts["ready"]), (1, 1))
            self.assertEqual(len(fake.calls), 1)
            self.assertEqual(summaries.read_ready("card_name"), {"t_3": "Plain names for factory work"})
            row = next(r for r in _rows(home) if r["input_digest"] == digest)
            self.assertEqual((row["status"], row["last_error"]), ("failed", "invalid stored input"))
            self.assertEqual(summaries.claim_due_pending(now=2.0), [])

    def test_invalid_stored_input_is_marked_failed_instead_of_crashing_the_drainer(self):
        with isolated_hermes_home() as home, _enabled():
            digest = summaries.enqueue_summary("card_name", "t_1", {"title": "x"})
            summaries.enqueue_summary("card_name", "t_2", {"title": "y"})
            with contextlib.closing(sqlite3.connect(_db(home))) as conn:
                conn.execute("UPDATE summaries SET input_json = '[1]' WHERE entity_key = 't_1'")
                conn.commit()
            claimed = summaries.claim_due_pending()
            self.assertEqual([c["entity_key"] for c in claimed], ["t_2"])
            row = next(r for r in _rows(home) if r["input_digest"] == digest)
            self.assertEqual((row["status"], row["last_error"]), ("failed", "invalid stored input"))


if __name__ == "__main__":
    unittest.main()
