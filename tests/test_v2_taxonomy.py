"""Zero-I/O tests for the canonical `/v2` taxonomy (`src/factonio/projections/taxonomy.py`).

The required `mutation-core` hook (`python3 tools/mutation_check.py`, `.factonio/mutation_manifest.json`) reruns this
module once per mutant under bare system `python3`, so it imports only the stdlib and `factonio.projections.taxonomy`;
the HTTP / Pydantic schema checks for the same payload live in `tests/test_v2_foundation.py`.
"""

from __future__ import annotations

import hashlib
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from factonio.projections import taxonomy  # noqa: E402

LEGACY_PAIRS = {
    "pr_gate": "change_gate", "spawn_implement": "spawn_build", "deterministic_verify": "mechanical_verify",
    "merge_pr": "land_change", "publish_pr": "publish_change", "design_approved": "approve_design",
    "restack_pr": "restack_change", "close_pr": "close_change",
}


class TestTaxonomy(unittest.TestCase):
    def test_every_legacy_pair_resolves_to_one_canonical_entry(self):
        for legacy, canonical in LEGACY_PAIRS.items():
            with self.subTest(legacy=legacy):
                self.assertEqual(taxonomy.canonical_code(legacy), canonical)
                self.assertEqual(taxonomy.classify(legacy), taxonomy.classify(canonical))
                entry = next(t for t in taxonomy.DECISION_TYPES if t.code == canonical)
                self.assertIn(legacy, entry.aliases)
        self.assertEqual(taxonomy.canonical_code("design_revision_requested"), "request_design_revision")

    def test_codes_and_aliases_are_unique_disjoint_and_closed(self):
        codes = [t.code for t in taxonomy.DECISION_TYPES]
        aliases = [a for t in taxonomy.DECISION_TYPES for a in t.aliases]
        self.assertEqual(len(codes), len(set(codes)))
        self.assertEqual(len(aliases), len(set(aliases)))
        self.assertEqual(set(codes) & set(aliases), set())
        categories = {c for c, _ in taxonomy.CATEGORIES}
        self.assertEqual(categories, {"human", "gate", "lifecycle", "verification", "audit", "system"})
        self.assertEqual(taxonomy.IMPORTANCES, ("routine", "key", "attention"))
        for t in taxonomy.DECISION_TYPES:
            with self.subTest(code=t.code):
                self.assertIn(t.category, categories)
                self.assertIn(t.importance, taxonomy.IMPORTANCES)
                self.assertTrue(t.label.strip() and t.label[0].isupper(), t.label)
                self.assertEqual(t.code, t.code.strip().lower())
        seeded = {"change_gate", "spawn_verify", "spawn_build", "mechanical_verify", "verify_panel_consensus",
                  "bootstrap_verify", "land_change", "harness_audit", "start_workstream", "workstream_completed",
                  "spawn_design", "countersign_rejection", "approve_design", "request_design_revision",
                  "escaped_regression", "archive_workstream", "publish_change", "restack_change", "close_change",
                  "note", "correction", "accept_risk"}
        self.assertEqual(seeded - set(codes), set())

    def test_a_duplicate_claim_fails_at_index_time(self):
        dup = (taxonomy.DecisionType("a", "A", "human", "key", ("b",)), taxonomy.DecisionType("b", "B", "human", "key"))
        with self.assertRaisesRegex(ValueError, "'b' is claimed by both 'a' and 'b'"):
            taxonomy._index(dup)
        with self.assertRaises(ValueError):
            taxonomy._index((taxonomy.DecisionType("a", "A", "human", "key"),) * 2)
        self.assertEqual(set(taxonomy._index(taxonomy.DECISION_TYPES)),
                         {c for t in taxonomy.DECISION_TYPES for c in (t.code, *t.aliases)})

    def test_registered_classification_and_normalization(self):
        C = taxonomy.Classification
        self.assertEqual(taxonomy.classify("change_gate"), C("change_gate", "Merge Gate check", "gate", "routine"))
        self.assertEqual(taxonomy.classify("  PR_Gate ", "human"), C("change_gate", "Merge Gate check", "gate",
                                                                    "routine"))
        # Glossary terms: a "merge gate" search finds change_gate rows by their canonical label (spec.md:121), and the
        # mechanical_verify label matches the `mechanical_verification` stage.
        self.assertEqual([t.code for t in taxonomy.DECISION_TYPES if "merge gate" in t.label.lower()], ["change_gate"])
        self.assertEqual(taxonomy.classify("deterministic_verify"),
                         C("mechanical_verify", "Mechanical Verification", "verification", "key"))
        self.assertEqual(taxonomy.classify("merge_pr"), C("land_change", "Change landed", "gate", "key"))
        self.assertEqual(taxonomy.classify("escaped_regression"),
                         C("escaped_regression", "Escaped regression", "audit", "attention"))
        self.assertEqual(taxonomy.classify("override_gate"), C("override_gate", "Gate override", "human", "attention"))
        self.assertEqual(taxonomy.canonical_code(" Custom_Code "), "custom_code")
        for bad in (None, 3, b"note"):
            with self.subTest(bad=bad), self.assertRaises(TypeError):
                taxonomy.classify(bad)  # type: ignore[arg-type]

    def test_unknown_codes_are_humanized_and_sorted_by_actor(self):
        C = taxonomy.Classification
        for actor in ("human", "cli", " Human "):
            with self.subTest(actor=actor):
                self.assertEqual(taxonomy.classify("pivot_scope", actor), C("pivot_scope", "Pivot scope", "human", "key"))
        for actor in (None, "orchestrator", "worker", "", 7):
            with self.subTest(actor=actor):
                self.assertEqual(taxonomy.classify("pivot_scope", actor),  # type: ignore[arg-type]
                                 C("pivot_scope", "Pivot scope", "system", "routine"))
        self.assertEqual(taxonomy.classify("override_retry_budget", "orchestrator"),
                         C("override_retry_budget", "Override retry budget", "human", "attention"))
        self.assertEqual(taxonomy.classify("", "human"), C("", "Unknown", "human", "key"))

    def test_decision_kind_evidence_governs_attention(self):
        C = taxonomy.Classification
        self.assertEqual(taxonomy.classify("weird", "orchestrator", {"decision_kind": "override"}),
                         C("weird", "Weird", "human", "attention"))
        self.assertEqual(taxonomy.classify("accept_risk", "human", {"decision_kind": "note"}),
                         C("accept_risk", "Risk accepted", "human", "key"))
        self.assertEqual(taxonomy.classify("override_x", "human", {"decision_kind": "correction"}),
                         C("override_x", "Override x", "human", "key"))
        self.assertEqual(taxonomy.classify("change_gate", "bot", {"decision_kind": "correction"}),
                         C("change_gate", "Merge Gate check", "human", "routine"))
        self.assertEqual(taxonomy.classify("note", "human", {"decision_kind": "note"}),
                         C("note", "Note", "human", "routine"))
        for evidence in (None, {}, {"decision_kind": "other"}, ["decision_kind"], {"kind": "override"}):
            with self.subTest(evidence=evidence):
                self.assertEqual(taxonomy.classify("change_gate", "bot", evidence),  # type: ignore[arg-type]
                                 C("change_gate", "Merge Gate check", "gate", "routine"))
        for kind in ([], {}, ["note"], 1, 0.5, True, None):
            for code in ("note", "override_x", "correction"):
                with self.subTest(kind=kind, code=code):  # non-string kinds read as an unknown kind, never raise
                    self.assertEqual(taxonomy.classify(code, "human", {"decision_kind": kind}),
                                     taxonomy.classify(code, "human", {"decision_kind": "other"}))
        self.assertEqual(taxonomy.classify("override_x", "human", {"decision_kind": []}).importance, "attention")

    def test_humanize_and_results(self):
        self.assertEqual(taxonomy.humanize("dead_worker"), "Dead worker")
        self.assertEqual(taxonomy.humanize("__stop__the_line_"), "Stop the line")
        self.assertEqual(taxonomy.humanize(""), "Unknown")
        self.assertEqual(taxonomy.humanize("_"), "Unknown")
        self.assertEqual(taxonomy.classify_result("PASS "), ("Pass", "ok"))
        self.assertEqual(taxonomy.classify_result("reject"), ("Reject", "bad"))
        self.assertEqual(taxonomy.classify_result("inconclusive"), ("Inconclusive", "warn"))
        self.assertEqual(taxonomy.classify_result("spawned"), ("Spawned", "info"))
        self.assertEqual(taxonomy.classify_result("skipped"), ("Skipped", "muted"))
        self.assertEqual(taxonomy.classify_result("brand_new"), ("Brand new", "muted"))
        for empty in ("", "  ", None, 5):
            with self.subTest(empty=empty):
                self.assertEqual(taxonomy.classify_result(empty), ("No result", "muted"))
        self.assertEqual(set(dict(taxonomy.RESULTS).values()), set(taxonomy.TONES))
        self.assertEqual(taxonomy.TONES, ("ok", "bad", "warn", "info", "muted"))
        for code in ("pass", "reject", "fail", "inconclusive", "blocked", "ready", "spawned", "merged", "approved",
                     "refused", "escalated"):
            self.assertIn(code, dict(taxonomy.RESULTS))

    def test_payload_closed_lists_and_content_version(self):
        payload = taxonomy.taxonomy_payload()
        self.assertEqual(list(payload), ["version", "decision_types", "results", "categories", "stages",
                                         "workstream_statuses", "inbox_kinds", "inbox_lanes", "merge_states",
                                         "intervention_types", "phases", "card_phases", "evidence_keys"])

        def pairs(key: str) -> list[tuple[str, str]]:
            return [(e["code"], e["label"]) for e in payload[key]]

        self.assertEqual(pairs("stages"), [
            ("define_design", "Define/Design"), ("build", "Build"), ("mechanical_verification", "Mechanical Verification"),
            ("ai_verification", "AI Verification"), ("merge_gate", "Merge Gate")])
        self.assertEqual(pairs("workstream_statuses"), [("needs_you", "Needs you"), ("attention", "Attention"),
                                                        ("in_progress", "In progress"), ("waiting", "Waiting"),
                                                        ("done", "Done")])
        self.assertEqual([c for c, _ in pairs("inbox_kinds")], [
            "land_change", "approve_design", "approve_harness", "reply_blocked", "review_rejection", "publish_change",
            "audit_finding", "specialist_rejection"])
        self.assertEqual(dict(pairs("inbox_kinds"))["review_rejection"], "Rejected")
        self.assertEqual(pairs("merge_states"), [("not_started", "Not started"), ("checking", "Checking"),
                                                 ("held", "Held"), ("ready", "Ready to merge"), ("merged", "Merged")])
        self.assertEqual(pairs("categories"), list(taxonomy.CATEGORIES))
        self.assertEqual(pairs("phases"), [
            ("define", "Define"), ("design", "Design"), ("build", "Build"), ("verify", "Verify"), ("publish", "Publish"),
            ("gate", "Gate"), ("merge", "Merge"), ("intake", "Intake"), ("harness", "Harness"), ("eval", "Eval"),
            ("escape", "Escape"), ("watchdog", "Watchdog"), ("retro", "Retro")])
        self.assertEqual(pairs("card_phases"), [
            ("define", "Define"), ("design", "Design"), ("build", "Build"), ("verify-code", "Code Check"),
            ("verify-behavior", "Behavior Check"), ("verify-formal", "Formal Check"),
            ("verify-specialist", "Specialist review"), ("assess", "Retry assessment")])
        self.assertEqual(payload["decision_types"][0], {"code": "change_gate", "label": "Merge Gate check",
                                                        "category": "gate", "importance": "routine",
                                                        "aliases": ["pr_gate"]})
        self.assertEqual(len(payload["decision_types"]), len(taxonomy.DECISION_TYPES))
        self.assertEqual(payload["results"][0], {"code": "pass", "label": "Pass", "tone": "ok"})
        self.assertEqual([r["code"] for r in payload["results"]], [c for c, _ in taxonomy.RESULTS])
        body = {k: v for k, v in payload.items() if k != "version"}
        digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(payload["version"], digest[:16])
        self.assertEqual(taxonomy.taxonomy_payload(), payload)


if __name__ == "__main__":
    unittest.main()
