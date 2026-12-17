"""`POST /v2/trail/evidence-draft`: the opt-in `factonio_evidence` slot, the pure draft core (closability, synonym
recovery, key whitelist, literal grounding, served text) and the read-only shell (zero store writes, single flight,
`429` busy, `owner-only`, barrier and secret scrubbing, `session_search` fallback), plus `taxonomy.evidence_keys`."""

from __future__ import annotations

import json
import random
import sqlite3
import threading
import unittest
from contextlib import closing
from pathlib import Path
from typing import Any, Optional
from unittest import mock

from tests._env import isolated_hermes_home
from tests.test_v2_trail_ledger import API, BARRIER, _assert_v2_error, _client, _get, _insert, _row, _ts, given

from factonio.foundation.vocabulary import ARTIFACT_KEYS
from factonio.projections import evidence

if given is not None:  # the ledger suite configures Hypothesis (no `.hypothesis/` in the checkout)
    from hypothesis import strategies as st

SHA = "0123456789abcdef0123456789abcdef01234567"
URL = "https://github.com/acme/app/pull/314"
SECRET = "sk-live-SECRET1234567890"
WEAK = {"merged_pr": 314, "pr_url": URL, "live_plugin_commit": SHA, "note": "done"}


def _draft(client: Any, body: Any) -> Any:
    return client.post(f"{API}/v2/trail/evidence-draft", json=body)


def _kanban(home: Path, card: str, runs: list[tuple[dict[str, Any], str]]) -> None:
    with closing(sqlite3.connect(home / "kanban.db")) as conn:
        conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, status TEXT)")
        conn.execute("CREATE TABLE task_runs (id INTEGER PRIMARY KEY, task_id TEXT, started_at REAL, ended_at REAL, "
                     "outcome TEXT, metadata TEXT, summary TEXT)")
        conn.execute("INSERT INTO tasks VALUES (?, 'card', 'done')", (card,))
        for meta, summary in runs:
            conn.execute("INSERT INTO task_runs (task_id, outcome, metadata, summary) VALUES (?, 'completed', ?, ?)",
                         (card, json.dumps(meta), summary))
        conn.commit()


def _seed(home: Path) -> None:
    """A weak-evidence verify row on card ``t_card`` with synonyms, a sibling on the card and a reserved row."""
    _insert([
        _row("d_weak", _ts(1), "verify_manual", phase="verify", why="checked it", card="t_card", workstream="ws",
             evidence={**WEAK, "log": f"{home}/runs/x.log"}),
        _row("d_sib", _ts(2), "test_run", phase="build", evidence={"tests_run": "42 passed"}, card="t_card",
             workstream="ws"),
        _row("d_land", _ts(3), "land_change", phase="merge", evidence={"merged_pr": 9}, workstream="ws"),
        _row("d_ok", _ts(4), "verify_manual", phase="verify", evidence={"pr_number": 3}),
        _row("d_old", _ts(5), "verify_manual", phase="verify", evidence={"x": 1}),
        _row("d_fix", _ts(6), "correction", actor="human", phase="verify", supersedes="d_old",
             evidence={"decision_kind": "correction", "pr_number": 4}),
    ])
    _kanban(home, "t_card", [({"phase": "build", "head_sha": SHA, "pr_number": 314, "published_pr": URL},
                              f"Opened PR #314 from {home}/wt"), ({"changed_files": ["a.py"]}, "")])


def _snapshot(home: Path) -> dict[str, tuple[int, int, bytes]]:
    """Every store file (``kanban.db*``, ``state.db*`` and all plugin data: ``trail.db*``, ``repos.json``, caches):
    (size, mtime_ns, bytes)."""
    out = {}
    for path in sorted(home.rglob("*")):
        if path.is_file() and (path.name.startswith(("kanban.db", "state.db")) or "plugin-data" in path.parts):
            st_ = path.stat()
            out[str(path)] = (st_.st_size, st_.st_mtime_ns, path.read_bytes())
    return out


def _trail_count() -> int:
    from factonio import trail

    with closing(sqlite3.connect(trail.trail_db_path())) as conn:
        return int(conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0])


class _Host:
    """A fake host plugin context: `redact_text` masks `SECRET`; `dispatch_tool` serves `session_search`."""

    def __init__(self, reply: Any = None, *, fail: bool = False) -> None:
        self.reply, self.fail, self.calls, self.forced = reply, fail, [], []

    def redact_text(self, text: str, *, force: bool = False) -> str:
        self.forced.append(force)
        return text.replace(SECRET, "«redacted»")

    def dispatch_tool(self, name: str, args: dict[str, Any]) -> str:
        self.calls.append((name, args))
        if self.fail:
            raise RuntimeError("session store unavailable")
        return json.dumps(self.reply)


class _Llm:
    """A fake ``ctx.llm`` returning ``text`` (or raising ``error``), optionally blocking until ``gate`` is set."""

    def __init__(self, text: str = "", *, error: Optional[BaseException] = None,
                 gate: Optional[threading.Event] = None) -> None:
        self.text, self.error, self.gate, self.messages, self.kwargs = text, error, gate, [], []
        self.started = threading.Event()

    def complete(self, messages: list[dict[str, str]], **kwargs: Any) -> Any:
        self.messages.append(messages)
        self.kwargs.append(kwargs)
        self.started.set()
        if self.gate is not None:
            self.gate.wait(10)
        if self.error is not None:
            raise self.error
        return mock.Mock(text=self.text)


PROOF = "python3 tools/run_tests.py"
SESSION = {"results": [
    {"session_id": "s_1", "snippet": f"ran {PROOF} and merged {URL}; token {SECRET}"},
    {"session_id": "s_2", "snippet": f"see the {BARRIER} scenario for d_weak"},
]}


class _SessionCitingLlm(_Llm):
    """Replies with a grounded `proof_command` citing the session excerpt, plus two claims that must not pass."""

    def complete(self, messages: list[dict[str, str]], **kwargs: Any) -> Any:
        ref = next(line.split(":", 1)[0] for line in messages[1]["content"].splitlines()
                   if line.split(": ", 2)[1:2] == ["Session"])
        self.text = json.dumps({"why": "PR 314 merged the fix.", "evidence": [
            {"key": "proof_command", "value": PROOF, "ref": ref, "confidence": "high"},
            {"key": "pr_number", "value": "999", "ref": "E1", "confidence": "medium"},
            {"key": "reviewer", "value": "bob", "ref": ref}]})
        return super().complete(messages, **kwargs)


class _ModelEnv:
    """Configured `factonio_evidence` model + bound host / llm, owner context."""

    def __init__(self, host: Any, llm: Any, *, worker: bool = False) -> None:
        self.patches = [
            mock.patch("factonio.config.config.resolve_explicit_evidence_model",
                       return_value={"phase": "evidence", "provider": "openrouter",
                                     "model": "anthropic/claude-haiku-4-5", "source": "auxiliary.factonio_evidence"}),
            mock.patch("factonio.config.config.is_worker_profile", return_value=worker),
            mock.patch("factonio.summaries.get_plugin_host", return_value=host),
            mock.patch("factonio.summaries.get_plugin_llm", return_value=llm),
        ]

    def __enter__(self) -> "_ModelEnv":
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        for p in reversed(self.patches):
            p.stop()


class TestPureCore(unittest.TestCase):
    def test_finding_resolution_is_note_only_for_overrides_and_reserved_rows(self):
        f = evidence.finding_resolution
        self.assertIsNone(f(flagged=False, is_override=True, is_reserved=True))
        self.assertEqual(f(flagged=True, is_override=False, is_reserved=False), "correction")
        self.assertEqual(f(flagged=True, is_override=True, is_reserved=False), "note_only")
        self.assertEqual(f(flagged=True, is_override=False, is_reserved=True), "note_only")

    def test_model_refusal_order(self):
        r = evidence.model_refusal
        self.assertEqual(r(resolution="note_only", configured=True, worker=False, bound=True), evidence.NOTE_ONLY)
        self.assertEqual(r(resolution="correction", configured=False, worker=True, bound=True), evidence.NO_MODEL)
        self.assertEqual(r(resolution="correction", configured=True, worker=True, bound=True), "owner-only")
        self.assertEqual(r(resolution="correction", configured=True, worker=False, bound=False), evidence.UNAVAILABLE)
        self.assertIsNone(r(resolution="correction", configured=True, worker=False, bound=True))
        self.assertEqual(evidence.PARTIAL_REFUSALS, {"owner-only", evidence.UNAVAILABLE})

    def test_synonyms_recover_only_recognized_shapes(self):
        cases = {("merged_pr", "314"): "pr_number", ("closed_pr_number", "#52"): "pr_number",
                 ("hotfix_pr", "7"): "pr_number", ("pr_url", URL): "url", ("live_plugin_commit", SHA): "commit",
                 ("base_sha", SHA.upper()): "commit", ("pr_number", "x"): "pr_number",
                 ("merged_pr", "0"): None, ("merged_pr", "abc"): None, ("pr_url", "github.com/x"): None,
                 ("live_plugin_commit", SHA[:39]): None, ("head_commit", SHA + "00"): None, ("reviewer", "bob"): None}
        for (key, value), expected in cases.items():
            with self.subTest(key=key, value=value):
                self.assertEqual(evidence.artifact_key(key, value), expected)

    def test_deterministic_rows_cite_their_key_and_never_take_non_scalars(self):
        excerpts = evidence.field_excerpts(evidence.SOURCE_ROW, None, {**WEAK, "flag": True, "files": ["a"],
                                                                       "ratio": 0.5, "blank": " "})
        rows = evidence.deterministic_rows(excerpts)
        self.assertEqual([(r["key"], r["value"], r["ref"], r["quote"], r["confidence"]) for r in rows], [
            ("pr_number", "314", "merged_pr", "merged_pr: 314", "high"), ("url", URL, "pr_url", f"pr_url: {URL}", "high"),
            ("commit", SHA, "live_plugin_commit", f"live_plugin_commit: {SHA}", "high")])
        self.assertTrue(all(r["source"] == "Row evidence" for r in rows))

    def test_model_output_is_parsed_fail_closed(self):
        context = evidence.bounded_context([evidence.Excerpt("Session", "s_1", f"merged {URL} today")])
        why, rows, unverified = evidence.parse_model_output("```json\n" + json.dumps({"why": "w", "evidence": [
            {"key": "url", "value": URL, "ref": "E1", "confidence": "high"},
            {"key": "pr_number", "value": "315", "ref": "E1"}, {"key": "reviewer", "value": "bob", "ref": "E1"},
            {"key": "url", "value": URL, "ref": "E9"}]}) + "\n```", context)
        self.assertEqual(why, "w")
        self.assertEqual([(r["key"], r["value"], r["source"], r["ref"], r["confidence"]) for r in rows],
                         [("url", URL, "Session", "s_1", "medium")])
        self.assertEqual([u["reason"] for u in unverified], ["not found in the cited excerpt",
                                                             "not a recognized evidence key", "cites no excerpt"])
        for bad in ("nope", "[]", json.dumps({"evidence": "x"}), json.dumps({"evidence": [1]}), None,
                    json.dumps({"evidence": [{}] * (evidence.MAX_MODEL_ROWS + 1)})):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                evidence.parse_model_output(bad, context)

    def test_context_is_bounded_and_barrier_excerpts_are_dropped_and_counted(self):
        big = [evidence.Excerpt("Trail", f"d_{i}", "x" * evidence.MAX_EXCERPT_CHARS) for i in range(40)]
        messages, context = evidence.model_input({"label": "L", "flag_kinds": ["weak_evidence"]}, big)
        self.assertLess(len(context), 40)
        self.assertLessEqual(sum(len(m["content"]) for m in messages), evidence.MAX_CONTEXT_CHARS)
        kept, dropped = evidence.scrub_excerpts([evidence.Excerpt("Trail", "a", f"the {BARRIER} set"),
                                                 evidence.Excerpt("Trail", f"{BARRIER}_x", "fine"),
                                                 evidence.Excerpt("Trail", "b", "a [redacted] word"),
                                                 evidence.Excerpt("Trail", "c", f"key {SECRET}")],
                                                lambda t: t.replace(SECRET, "«redacted»"))
        self.assertEqual((dropped, [(e.ref, e.text) for e in kept]), (3, [("c", "key «redacted»")]))

    def test_grounding_is_literal_never_whitespace_folded(self):
        for text in ("proof output: 73\npassed", "proof output: 73\tpassed", "proof output: 73   passed",
                     "proof output: 73 \n passed"):
            with self.subTest(text=text):
                context = evidence.bounded_context([evidence.Excerpt("Session", "s_1", text)])
                _, rows, unverified = evidence.parse_model_output(json.dumps({"evidence": [
                    {"key": "tests_run", "value": "73 passed", "ref": "E1"}]}), context)
                self.assertEqual((rows, unverified), ([], [{"claim": "tests_run: 73 passed",
                                                            "reason": "not found in the cited excerpt"}]))
        context = evidence.bounded_context([evidence.Excerpt("Session", "s_1", "proof\n\toutput:  73 passed\nok")])
        _, rows, unverified = evidence.parse_model_output(json.dumps({"evidence": [
            {"key": "tests_run", "value": "73 passed", "ref": "E1"}]}), context)
        self.assertEqual(([(r["value"], r["quote"]) for r in rows], unverified),
                         ([("73 passed", "proof output: 73 passed ok")], []))
        long = "a\n" * 200 + "73 passed" + "\tb" * 200
        quote = evidence.quote_of(long, "73 passed")
        self.assertTrue(quote is not None and "73 passed" in quote and len(quote) <= evidence.QUOTE_CHARS, quote)
        self.assertIsNone(evidence.quote_of("x 73  passed", "73  passed"))

    def test_model_input_budget_covers_every_message_and_bounds_grounding(self):
        item = {"label": "L" * 2_000, "flag_kinds": ["weak_evidence"]}
        sibs = [evidence.Excerpt("Trail", f"d_{i:02}", f"tests_run: {i} passed " + "x" * 1_900) for i in range(20)]
        messages, context = evidence.model_input(item, sibs)
        self.assertLessEqual(sum(len(m["content"]) for m in messages), evidence.MAX_CONTEXT_CHARS)
        self.assertEqual([m["role"] for m in messages], ["system", "user"])
        self.assertEqual(list(context.values()), sibs[:len(context)])
        for ref, ex in context.items():
            self.assertIn(f"{ref}: Trail: {ex.text}", messages[1]["content"])
        self.assertEqual(len(context), 11)
        self.assertGreater(sum(len(m["content"]) for m in messages) + 1 + len(sibs[11].text) + 16,
                           evidence.MAX_CONTEXT_CHARS)
        claims = [{"key": "tests_run", "value": f"{i} passed", "ref": f"E{i + 1}"} for i in range(14)]
        _, rows, unverified = evidence.parse_model_output(json.dumps({"evidence": claims}), context)
        self.assertEqual([r["ref"] for r in rows], [f"d_{i:02}" for i in range(11)])
        self.assertEqual([u["reason"] for u in unverified], ["cites no excerpt"] * 3)

    def test_core_is_zero_io(self):
        import ast

        tree = ast.parse(Path(evidence.__file__).read_text(encoding="utf-8"))
        names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        names |= {"." * n.level + (n.module or "") for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertEqual(sorted(names), ["..foundation.validators", "..foundation.vocabulary", ".served", "__future__",
                                         "dataclasses", "json", "re", "typing"])

    def test_taxonomy_serves_the_audit_artifact_keys(self):
        from factonio.projections import taxonomy
        from factonio.trail import audit

        self.assertIs(audit.ARTIFACT_KEYS, ARTIFACT_KEYS)
        self.assertEqual(taxonomy.taxonomy_payload()["evidence_keys"], list(ARTIFACT_KEYS))
        with isolated_hermes_home():
            body = _client().get(f"{API}/v2/meta/taxonomy").json()
        self.assertEqual(body["evidence_keys"], list(ARTIFACT_KEYS))


def _check_grounding(texts: list[str], claims: list[tuple[str, str, str]]) -> None:
    """Every served row: an artifact key, its value literally in the cited excerpt and in its quote; every other
    claim is unverified (none is lost)."""
    context = evidence.bounded_context([evidence.Excerpt("Session", f"s_{i}", t) for i, t in enumerate(texts)])
    reply = json.dumps({"evidence": [{"key": k, "value": v, "ref": r} for k, v, r in claims]})
    _, rows, unverified = evidence.parse_model_output(reply, context)
    by_ref = {ex.ref: ex.text for ex in context.values()}
    for row in rows:
        assert row["key"] in ARTIFACT_KEYS, row
        assert row["value"] in by_ref[row["ref"]] and row["value"] in row["quote"], row
        assert len(row["quote"]) <= evidence.QUOTE_CHARS, row
    assert len(rows) + len(unverified) == len(claims)
    body = evidence.assemble(item={"id": "d", "finding_resolution": "correction", "phase": "verify"}, rows=rows,
                             unverified=unverified, sources=[], model=None, model_failed=False, why=None)
    assert all(r["value"] in r["quote"] and r["key"] in ARTIFACT_KEYS for r in body["draft"]["evidence"])


_WORDS = ["314", URL, SHA, "pass", "a b", "x  y", "PR", "#52", "/home/u/x", f"{BARRIER}", "ok"]


class TestGroundingProperty(unittest.TestCase):
    def test_seeded_grounding_walks(self):
        rng = random.Random(7)
        keys = [*ARTIFACT_KEYS, "reviewer", "merged_pr", ""]
        for _ in range(300):
            texts = [" ".join(rng.choices(_WORDS, k=rng.randint(0, 6))) for _ in range(rng.randint(1, 4))]
            claims = [(rng.choice(keys), rng.choice(_WORDS), rng.choice(["E1", "E2", "E3", "E9"]))
                      for _ in range(rng.randint(0, 6))]
            _check_grounding(texts, claims)

    if given is not None:
        @given(st.lists(st.text(max_size=80), min_size=1, max_size=4),
               st.lists(st.tuples(st.sampled_from([*ARTIFACT_KEYS, "reviewer"]), st.text(max_size=30),
                                  st.sampled_from(["E1", "E2", "E5"])), max_size=6))
        def test_property_values_are_literally_grounded(self, texts, claims):
            _check_grounding(texts, claims)


class TestModelSlot(unittest.TestCase):
    def test_unset_slot_is_none_and_explicit_slot_resolves(self):
        from factonio.config import config as cfg

        with isolated_hermes_home() as home:
            self.assertIsNone(cfg.resolve_explicit_evidence_model())
            (home / "config.yaml").write_text("auxiliary:\n  factonio_evidence:\n    provider: auto\n    model: m-small\n",
                                              encoding="utf-8")
            with mock.patch("hermes_cli.config.load_config_readonly", return_value={}, create=True):
                self.assertEqual(cfg.resolve_explicit_evidence_model(), {
                    "phase": "evidence", "provider": None, "model": "m-small", "source": "auxiliary.factonio_evidence"})


class TestDraftApi(unittest.TestCase):
    def test_deterministic_draft_without_a_model_writes_nothing(self):
        with isolated_hermes_home() as home:
            _seed(home)
            client = _client()
            before, rows_before = _snapshot(home), _trail_count()
            self.assertTrue({"kanban.db", "trail.db"} <= {Path(k).name for k in before}, before.keys())
            res = _draft(client, {"decision_id": "d_weak"})
            self.assertEqual(res.status_code, 200, res.text)
            body = res.json()
            self.assertEqual((_snapshot(home), _trail_count()), (before, rows_before))
        self.assertEqual((body["decision_id"], body["status"], body["closes_finding"], body["model"]),
                         ("d_weak", "drafted", True, None))
        self.assertEqual((body["draft"]["kind"], body["draft"]["phase"]), ("correction", "verify"))
        got = [(r["key"], r["value"], r["source"], r["ref"]) for r in body["draft"]["evidence"]]
        self.assertEqual(got, [("pr_number", "314", "Row evidence", "merged_pr"), ("url", URL, "Row evidence", "pr_url"),
                               ("commit", SHA, "Row evidence", "live_plugin_commit"),
                               ("head_sha", SHA, "Card", "t_card run 1"),
                               ("tests_run", "42 passed", "Trail", "d_sib")])
        self.assertTrue(set(r["key"] for r in body["draft"]["evidence"]) <= set(ARTIFACT_KEYS))
        self.assertTrue(all(r["value"] in r["quote"] for r in body["draft"]["evidence"]))
        self.assertEqual(body["sources"], [{"kind": "trail", "available": True, "reason": None},
                                           {"kind": "card", "available": True, "reason": None},
                                           {"kind": "session", "available": False,
                                            "reason": "No evidence model is set."}])
        self.assertEqual(body["unverified"], [])

    def test_ledger_items_carry_finding_resolution_and_the_model_flag(self):
        with isolated_hermes_home() as home:
            _seed(home)
            client = _client()
            items = {i["id"]: i for i in _get(client, "?limit=200").json()["items"]}
            body = _get(client).json()
            with _ModelEnv(_Host(), _Llm()):
                configured = _get(client).json()["evidence_draft"]
            note = _draft(client, {"decision_id": "d_land"}).json()
        self.assertEqual({k: i["finding_resolution"] for k, i in items.items()},
                         {"d_weak": "correction", "d_sib": None, "d_land": "note_only", "d_ok": None, "d_old": None,
                          "d_fix": None})
        self.assertEqual((body["evidence_draft"], configured), ({"model_configured": False}, {"model_configured": True}))
        self.assertEqual((note["status"], note["closes_finding"], note["draft"]["kind"], note["draft"]["phase"]),
                         ("drafted", False, "note", "merge"))
        self.assertEqual(note["sources"][2]["reason"], "A correction cannot close this finding.")

    def test_error_statuses(self):
        with isolated_hermes_home() as home:
            _seed(home)
            client = _client()
            _assert_v2_error(self, _draft(client, {"decision_id": "d_nope"}), 404, "not_found")
            for unflagged in ("d_ok", "d_old", "d_fix"):
                _assert_v2_error(self, _draft(client, {"decision_id": unflagged}), 409, "conflict")
            for bad in ({}, {"decision_id": "d_weak", "x": 1}, {"decision_id": 1}, {"decision_id": " "},
                        {"decision_id": "a\x00b"}, {"decision_id": None}, [], "d_weak"):
                with self.subTest(bad=bad):
                    _assert_v2_error(self, _draft(client, bad), 422, "invalid_request")
            _assert_v2_error(self, client.post(f"{API}/v2/trail/evidence-draft?x=1", json={"decision_id": "d_weak"}),
                             422, "invalid_request")
            (home / "kanban.db").unlink()
            (home / "kanban.db").mkdir()
            _assert_v2_error(self, _draft(client, {"decision_id": "d_weak"}), 503, "store_unavailable")
            from factonio import trail

            trail.trail_db_path().unlink()
            trail.trail_db_path().write_bytes(b"not a database" * 100)
            _assert_v2_error(self, _draft(client, {"decision_id": "d_weak"}), 503, "store_unavailable")
            status = client.get(f"{API}/status").json()
        self.assertIn("v2_evidence_draft", status["capabilities"])

    def _model_draft(self, host: Any, llm: Any, *, worker: bool = False) -> tuple[dict[str, Any], Path]:
        with isolated_hermes_home() as home, _ModelEnv(host, llm, worker=worker):
            _seed(home)
            before = _snapshot(home)
            res = _draft(_client(), {"decision_id": "d_weak"})
            self.assertEqual(res.status_code, 200, res.text)
            self.assertEqual(_snapshot(home), before)
            return res.json(), home

    def test_model_draft_is_grounded_redacted_and_barrier_scrubbed(self):
        host, llm = _Host(SESSION), _SessionCitingLlm()
        body, home = self._model_draft(host, llm)
        self.assertEqual((body["status"], body["closes_finding"], body["model"]),
                         ("drafted", True, {"slot": "factonio_evidence", "model_short": "claude-haiku-4-5"}))
        self.assertEqual([(r["key"], r["value"], r["ref"], r["confidence"]) for r in body["draft"]["evidence"]
                          if r["source"] == "Session"], [("proof_command", PROOF, "s_1", "medium")])
        self.assertEqual(body["unverified"], [{"claim": "pr_number: 999", "reason": "not found in the cited excerpt"},
                                              {"claim": "reviewer: bob", "reason": "not a recognized evidence key"}])
        self.assertEqual(body["draft"]["why"], "PR 314 merged the fix.")
        prompt = json.dumps(llm.messages, ensure_ascii=False)
        self.assertNotIn(SECRET, prompt)
        self.assertNotIn(BARRIER, prompt.lower())
        self.assertNotIn(str(home), prompt)
        self.assertIn("«redacted»", prompt)
        self.assertLessEqual(sum(len(m["content"]) for m in llm.messages[0]), evidence.MAX_CONTEXT_CHARS)
        self.assertEqual((llm.kwargs[0]["task"], llm.kwargs[0]["max_tokens"]), ("factonio_evidence", 800))
        self.assertLessEqual(llm.kwargs[0]["timeout"], 20.0)
        self.assertTrue(host.forced and all(host.forced))
        self.assertEqual(host.calls, [("session_search", {"query": "t_card", "limit": 3})])
        self.assertEqual(body["sources"][2], {"kind": "session", "available": True,
                                              "reason": "1 excerpt(s) withheld by the Information Barrier."})

    def test_model_failures_are_partial_with_deterministic_rows(self):
        for llm, reason in ((_Llm("not json"), "The evidence model returned an invalid draft."),
                            (_Llm(error=RuntimeError("boom")), "The evidence model failed."),
                            (_Llm(error=TimeoutError()), "The evidence model timed out.")):
            with self.subTest(reason=reason):
                body, _ = self._model_draft(_Host(SESSION), llm)
                self.assertEqual((body["status"], body["model"], body["unverified"]), ("partial", None, []))
                self.assertEqual(len(body["draft"]["evidence"]), 5)
                self.assertEqual(body["sources"][-1], {"kind": "model", "available": False, "reason": reason})

    def test_worker_context_refuses_the_model_tier(self):
        host, llm = _Host(SESSION), _SessionCitingLlm()
        body, _ = self._model_draft(host, llm, worker=True)
        self.assertEqual((body["status"], body["model"], llm.messages, host.calls), ("partial", None, [], []))
        self.assertEqual(body["sources"][2], {"kind": "session", "available": False, "reason": "owner-only"})
        self.assertEqual(len(body["draft"]["evidence"]), 5)

    def test_unavailable_session_search_still_drafts_from_trail_and_card(self):
        for host in (_Host(fail=True), _Host({"success": False, "error": "no store"}), mock.Mock(spec=["redact_text"])):
            with self.subTest(host=host):
                if isinstance(host, mock.Mock):
                    host.redact_text.side_effect = lambda text, force=False: text
                llm = _Llm(json.dumps({"evidence": []}))
                body, _ = self._model_draft(host, llm)
                self.assertEqual((body["status"], len(llm.messages)), ("drafted", 1))
                self.assertFalse(body["sources"][2]["available"])
                self.assertTrue(body["sources"][2]["reason"])
                self.assertEqual(len(body["draft"]["evidence"]), 5)

    def test_single_flight_per_id_and_busy_for_another_id(self):
        from dashboard import plugin_api

        drafter = plugin_api._evidence_drafter
        joined = threading.Event()

        class _Done(threading.Event):
            def wait(self, timeout: Optional[float] = None) -> bool:
                joined.set()
                return super().wait(timeout)

        class _WatchedFlight(drafter._Flight):
            def __init__(self) -> None:
                super().__init__()
                self.done = _Done()

        gate = threading.Event()
        llm = _Llm(json.dumps({"evidence": []}), gate=gate)
        with isolated_hermes_home() as home, _ModelEnv(_Host(SESSION), llm), \
                mock.patch.object(drafter, "_Flight", _WatchedFlight):
            _seed(home)
            _insert([_row("d_weak2", _ts(9), "verify_manual", phase="verify", evidence={"merged_pr": 5})])
            client = _client()
            results: list[Any] = []
            threads = [threading.Thread(target=lambda: results.append(_draft(client, {"decision_id": "d_weak"})))
                       for _ in range(2)]
            threads[0].start()
            self.assertTrue(llm.started.wait(10))
            threads[1].start()
            # Open the gate only once the second request is parked on the leader's flight; otherwise it can
            # arrive after the flight ends and (correctly) lead a second one.
            self.assertTrue(joined.wait(10))
            busy = _draft(client, {"decision_id": "d_weak2"})
            gate.set()
            for t in threads:
                t.join(10)
        _assert_v2_error(self, busy, 429, "busy")
        self.assertEqual(busy.headers["retry-after"], "5")
        self.assertEqual([r.status_code for r in results], [200, 200])
        self.assertEqual(results[0].json(), results[1].json())
        self.assertEqual(len(llm.messages), 1)


if __name__ == "__main__":
    unittest.main()
