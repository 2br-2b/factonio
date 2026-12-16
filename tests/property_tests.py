"""Hypothesis property tests over Factonio's pure-core invariants (the required `property-tests` hook).

Run with ``uv run --with hypothesis==6.131.9 --with ruamel.yaml==0.18.16 python3 -m unittest tests/property_tests.py
-v`` (ruamel: the YAML loader the CI extractors need). The file is not named ``test_*.py``, so plain
``python3 -m unittest discover -s tests`` stays free of third-party dependencies.
Every test uses bounded, derandomized settings with ``database=None`` and Hypothesis' storage directory (its
constants cache) lives in a temporary directory: reruns are identical and no ``.hypothesis/`` directory is written
to the working tree.
"""

from __future__ import annotations

import atexit
import base64
import copy
import importlib
import importlib.util
import io
import json
import math
import re
import shutil
import sys
import tempfile
import types
import unittest
import unicodedata
import urllib.parse
from pathlib import Path
from typing import Any, Optional

from hypothesis import configuration, given, settings
from hypothesis import strategies as st

_HYPOTHESIS_HOME = tempfile.mkdtemp(prefix="factonio-hypothesis-")
atexit.register(shutil.rmtree, _HYPOTHESIS_HOME, True)
configuration.set_hypothesis_home_dir(_HYPOTHESIS_HOME)

ROOT = Path(__file__).resolve().parent.parent
_PKG = "_factonio_properties"


def _load(name: str) -> types.ModuleType:
    """Import a plugin module through a synthetic package (relative imports resolve, `__init__` never runs)."""
    if _PKG not in sys.modules:
        pkg = types.ModuleType(_PKG)
        pkg.__path__ = [str(ROOT / "src" / "factonio")]
        sys.modules[_PKG] = pkg
    return importlib.import_module(f"{_PKG}.{name}")


def _load_template(name: str = "python_architecture_invariants") -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(f"_template_{name}", ROOT / "src" / "factonio" / "harness" / "templates" /
                                                  f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


validators = _load("foundation.validators")
vocabulary = _load("foundation.vocabulary")
render = _load("trail.render")
harness = _load("harness")
harness_schema = _load("harness.schema")
harness_loosening = _load("harness.loosening")
harness_stateful = _load("harness.stateful_core")
harness_profiles = _load("harness.profiles")
harness_detect = _load("harness.detect")
_load("adapters.stacks").register_builtin_stack_packs()  # the synthetic package never runs `__init__` registration
verification = _load("verification.panel")
formal = _load("verification.formal")
live_progress = _load("trail.live_progress")
config = _load("config.config")
summaries_core = _load("summaries.core")
registries = _load("foundation.registries")
runner_common = _load("adapters.runners.common")
_runners = _load("adapters.runners")
for _runner in (_runners.HostEnvRunner(), _runners.MiseEnvRunner(), _runners.DevcontainerEnvRunner()):
    registries.ENV_RUNNER_REGISTRY.register_once(_runner.id, _runner)
_load("adapters.reports").register_builtin_report_parsers()
ports = _load("foundation.ports")
git_cli = _load("foundation.git_cli")
build_progress = _load("metrics.build_progress")
closure = _load("metrics.workstream_closure")
template = _load_template()
crap_check = _load_template("crap_check")
baseline_ratchet = _load_template("baseline_ratchet")

BOUNDED = settings(max_examples=60, deadline=None, derandomize=True, database=None)
NAME = st.text(alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-", min_size=1, max_size=20)
SEGMENT = st.text(alphabet="abcdefghij", min_size=1, max_size=5)
REL_PATH = st.lists(SEGMENT, min_size=1, max_size=4).map("/".join)
# Printable text: terminal control sequences are a separate barrier concern (`vocabulary.fold_text`).
SAFE_TEXT = st.text(alphabet=st.characters(blacklist_categories=("Cs", "Cc", "Cf"), blacklist_characters="\\`|"),
                    max_size=40)
LINE_BREAKING_TEXT = st.lists(st.sampled_from(["a", " ", "\r", "\n", "\r\n", "|"]), max_size=12).map("".join)
HOLDOUT_SPELLINGS = st.sampled_from(["holdout/s1.md", "HOLDOUT", "ho\x1b[31mldout/x", "h\u200bo\u200bldout", "ｈｏｌｄｏｕｔ"])
GAP_WAIVER_STACKS = ("python", "go", "rust")
_WAIVER_PATHS = st.one_of(st.none(), st.lists(st.sampled_from(["src/**", "lib/*.py", "a/b/**", "docs/**"]), min_size=1,
                                              max_size=4, unique=True))


@st.composite
def _gap_waivers(draw: Any) -> list[dict[str, Any]]:
    """A valid `gap_waivers` list: per drawn gap, one all-stacks waiver or 1-3 stack-scoped ones."""
    out: list[dict[str, Any]] = []
    for gap in draw(st.lists(st.sampled_from(vocabulary.GAP_IDS), min_size=1, max_size=4, unique=True)):
        stacks = draw(st.one_of(st.just([None]), st.lists(st.sampled_from(GAP_WAIVER_STACKS), min_size=1, unique=True)))
        for stack in stacks:
            paths = draw(_WAIVER_PATHS)
            out.append({"gap": gap, "reason": "why", **({"stack": stack} if stack else {}),
                        **({"paths": paths} if paths else {})})
    return out


GAP_WAIVERS = _gap_waivers()


class TestValidatorsProperties(unittest.TestCase):
    @BOUNDED
    @given(owner=NAME, name=NAME)
    def test_normalize_repo_is_idempotent_and_slug_is_safe(self, owner: str, name: str) -> None:
        full, slug = validators.normalize_repo(f"{owner}/{name}")
        self.assertEqual(full, f"{owner}/{name}")
        self.assertEqual(validators.normalize_repo(full), (full, slug))
        self.assertEqual(validators.normalize_repo(f"https://github.com/{full}"), (full, slug))
        self.assertLessEqual(len(slug), 64)
        self.assertRegex(slug, r"\A[a-z0-9-]*\Z")

    @BOUNDED
    @given(sha=st.text(alphabet="0123456789abcdefABCDEF", min_size=40, max_size=40), cut=st.integers(1, 39))
    def test_full_sha_lowercases_and_refuses_abbreviations(self, sha: str, cut: int) -> None:
        self.assertEqual(validators.validate_full_sha(sha), sha.lower())
        with self.assertRaises(ValueError):
            validators.validate_full_sha(sha[:cut])

    @BOUNDED
    @given(text=st.text(max_size=60))
    def test_single_line_and_workstream_dirname_are_idempotent(self, text: str) -> None:
        line = validators.single_line(text)
        self.assertNotIn("\n", line)
        self.assertEqual(validators.single_line(line), line)
        workstream = validators.safe_workstream_dirname(text)
        self.assertRegex(workstream, r"\A[a-z0-9-]+\Z")
        self.assertEqual(validators.safe_workstream_dirname(workstream), workstream)

    @BOUNDED
    @given(value=st.one_of(st.integers(-3, 50), st.none(), st.booleans(), st.floats(), st.text(max_size=5),
                           st.lists(st.integers(), max_size=2)))
    def test_retry_limit_accepts_only_positive_ints(self, value: Any) -> None:
        if type(value) is int and value >= 1:
            self.assertEqual(validators.validate_retry_limit(value), value)
            return
        with self.assertRaisesRegex(ValueError, r"\Amax_retries must be"):
            validators.validate_retry_limit(value)

    @BOUNDED
    @given(name=st.sampled_from(sorted(validators.MODEL_PHASE_SELECTORS)), pad=st.sampled_from(["", " ", "\t"]),
           upper=st.booleans())
    def test_model_phase_selector_is_spelling_insensitive(self, name: str, pad: str, upper: bool) -> None:
        raw = pad + (name.upper() if upper else name) + pad
        phase, subphase = validators.resolve_model_phase_selector(raw)
        self.assertEqual((phase, subphase), validators.MODEL_PHASE_SELECTORS[name])
        self.assertIn(phase, vocabulary.PHASES)
        self.assertIn(subphase, (None, "verify-code", "verify-behavior"))

    @BOUNDED
    @given(key=st.text(alphabet=st.characters(min_codepoint=0x21, max_codepoint=0x7e), min_size=1, max_size=128),
           bad=st.sampled_from([" ", "\t", "\n", "\x00", "\x1b", "\u00a0", "\u2028"]), at=st.integers(0, 128))
    def test_idempotency_keys_pass_unchanged_or_fail_closed(self, key: str, bad: str, at: int) -> None:
        if vocabulary.contains_holdout_reference(key):
            return
        self.assertIs(validators.validate_idempotency_key(key), key)
        for rejected in (key[:at] + bad + key[at:], key + "x" * (129 - len(key))):
            with self.assertRaises(ValueError):
                validators.validate_idempotency_key(rejected)

    @BOUNDED
    @given(evidence=st.dictionaries(NAME, st.one_of(st.integers(), SAFE_TEXT, st.lists(st.integers(), max_size=3)),
                                    max_size=5),
           why=SAFE_TEXT, pad=st.sampled_from(["", " ", "\n"]))
    def test_decision_fingerprint_ignores_key_order_and_padding_only(self, evidence: dict[str, Any], why: str,
                                                                     pad: str) -> None:
        fingerprint = validators.decision_request_fingerprint(decision="note", why=why, evidence=evidence)
        self.assertRegex(fingerprint, r"\A[0-9a-f]{64}\Z")
        reordered = dict(reversed(list(evidence.items())))
        self.assertEqual(validators.decision_request_fingerprint(decision=pad + "note", why=why + pad,
                                                                 evidence=reordered), fingerprint)
        self.assertNotEqual(validators.decision_request_fingerprint(decision="note", why=why + "!", evidence=evidence),
                            fingerprint)


JSON_LEAVES = st.one_of(st.none(), st.booleans(), st.integers(), st.floats(), SAFE_TEXT, HOLDOUT_SPELLINGS)
JSON_VALUES = st.recursive(JSON_LEAVES, lambda kids: st.lists(kids, max_size=4)
                           | st.dictionaries(st.one_of(SAFE_TEXT, HOLDOUT_SPELLINGS), kids, max_size=4), max_leaves=12)


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for k, v in value.items() for s in (*_strings(k), *_strings(v))]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


class TestVocabularyProperties(unittest.TestCase):
    @BOUNDED
    @given(prefix=SAFE_TEXT, marker=HOLDOUT_SPELLINGS, suffix=SAFE_TEXT)
    def test_redaction_withholds_the_whole_field(self, prefix: str, marker: str, suffix: str) -> None:
        self.assertEqual(vocabulary.redact_holdout_text(prefix + marker + suffix), vocabulary.HOLDOUT_REDACTED)

    @BOUNDED
    @given(value=JSON_VALUES)
    def test_scrub_public_leaves_no_holdout_reference_or_non_finite_float(self, value: Any) -> None:
        scrubbed = vocabulary.scrub_public(value)
        self.assertFalse(any(vocabulary.contains_holdout_reference(s) for s in _strings(scrubbed)))
        json.dumps(scrubbed, allow_nan=False)
        self.assertEqual(vocabulary.scrub_public(scrubbed), scrubbed)

    @BOUNDED
    @given(text=SAFE_TEXT)
    def test_text_without_holdout_passes_scrub_public_unchanged(self, text: str) -> None:
        if not vocabulary.contains_holdout_reference(text):
            self.assertEqual(vocabulary.scrub_public({"k": [text]}), {"k": [text]})


HOST_PATHS = st.sampled_from([
    "/home/u/x.md", "/", "~/a", "~\\a", "C:\\x", "d:/x", "/tmp/y", "see /Users/a/b", "x (/var/z)", "a=~/q",
    "plugin-data/factonio", "x/.hermes/y", "HERMES_HOME", "Hermes-Home", " /opt/a",
])
PROSE = st.sampled_from(["a...b", "3f80d2a..a0d89dd", "GET /cards", "feat/x", "acme/api", "panel (a/b)", ".."])
HOST_JSON = st.recursive(st.one_of(st.none(), st.integers(), SAFE_TEXT, HOST_PATHS, PROSE),
                         lambda kids: st.lists(kids, max_size=4) | st.dictionaries(SAFE_TEXT, kids, max_size=4),
                         max_leaves=12)


def _leaves(value: Any) -> list[Any]:
    if isinstance(value, dict):
        return [x for v in value.values() for x in _leaves(v)]
    if isinstance(value, list):
        return [x for v in value for x in _leaves(v)]
    return [value]


class TestHostPathScrubProperties(unittest.TestCase):
    @BOUNDED
    @given(value=HOST_JSON)
    def test_scrub_host_paths_leaves_no_host_path_value_and_is_idempotent(self, value: Any) -> None:
        scrubbed = vocabulary.scrub_host_paths(value)
        if not vocabulary.is_host_path_value(value):
            self.assertFalse(any(vocabulary.is_host_path_value(x) for x in _leaves(scrubbed)))
        self.assertEqual(vocabulary.scrub_host_paths(scrubbed), scrubbed)
        kept = [x for x in _leaves(value) if not vocabulary.is_host_path_value(x)]
        self.assertTrue(all(x in kept for x in _leaves(scrubbed)))

    @BOUNDED
    @given(path=HOST_PATHS, prose=PROSE)
    def test_host_paths_are_caught_and_prose_survives(self, path: str, prose: str) -> None:
        self.assertTrue(vocabulary.is_host_path_value(path))
        self.assertEqual(vocabulary.scrub_host_paths({"p": path, "q": [prose, path]}), {"q": [prose]})


SHAS = st.sampled_from(["a" * 40, "A" * 40, "b" * 40])
LOCAL_TARGET = st.fixed_dictionaries({
    "repo": st.sampled_from(["acme/api", "ACME/api", "acme/web", None]), "branch": st.sampled_from(["feat/x", "feat/y"]),
    "head_sha": SHAS, "base_branch": st.sampled_from(["main", "dev", None]),
})
PROMO_CARD = st.fixed_dictionaries({
    "workstream": st.sampled_from(["ws", "other"]),
    "pr": st.one_of(st.none(), st.just({"repo": "acme/api", "number": 7})),
    "local_target": st.one_of(LOCAL_TARGET, st.none(), st.just("feat/x")),
})
PUBLISHED = st.fixed_dictionaries({
    "repo": st.sampled_from(["acme/api", "acme/web"]), "branch": st.sampled_from(["feat/x", "feat/y"]),
    "head_sha": st.sampled_from(["a" * 40, "b" * 40]), "base_branch": st.sampled_from(["main", "dev", None]),
    "change_id": st.integers(1, 99), "url": st.none(),
})


class TestPublishPromotionProperties(unittest.TestCase):
    @BOUNDED
    @given(cards=st.lists(PROMO_CARD, max_size=6), entries=st.lists(PUBLISHED, max_size=4))
    def test_promotion_is_idempotent_exact_and_keeps_local_target(self, cards: list[dict[str, Any]],
                                                                  entries: list[dict[str, Any]]) -> None:
        cards_mod = _load("metrics.cards")
        before = json.loads(json.dumps(cards))
        cards_mod.promote_published_cards(cards, {"ws": entries})
        once = json.loads(json.dumps(cards))
        cards_mod.promote_published_cards(cards, {"ws": entries})
        self.assertEqual(cards, once)
        for old, new in zip(before, cards, strict=True):
            self.assertEqual(new["local_target"], old["local_target"])
            if old["pr"] is not None or new["pr"] == old["pr"]:
                self.assertEqual(new["pr"], old["pr"])
                continue
            target, pr = old["local_target"], new["pr"]
            self.assertEqual((old["workstream"], pr["published"], pr["number"]), ("ws", True, pr["change_id"]))
            self.assertTrue(any(
                e["change_id"] == pr["number"] and e["repo"] == target["repo"].lower() and e["branch"] == target["branch"]
                and e["head_sha"] == target["head_sha"].lower()
                and (None in (e["base_branch"], target["base_branch"]) or e["base_branch"] == target["base_branch"])
                for e in entries))


RECALL_ITEM = st.fixed_dictionaries({
    "category": st.sampled_from(["escapes", "superseded", "rejects_and_blocks", "keyword"]),
    "id": SAFE_TEXT, "decision": st.one_of(SAFE_TEXT, HOLDOUT_SPELLINGS), "why": st.one_of(SAFE_TEXT, HOLDOUT_SPELLINGS),
    "workstream": SAFE_TEXT, "phase": SAFE_TEXT,
})
TRAIL_ROW = st.fixed_dictionaries({
    "ts": SAFE_TEXT, "workstream": SAFE_TEXT, "phase": SAFE_TEXT, "card_id": SAFE_TEXT, "actor": SAFE_TEXT,
    "decision": LINE_BREAKING_TEXT, "why": LINE_BREAKING_TEXT, "result": SAFE_TEXT,
})


class TestTrailRenderProperties(unittest.TestCase):
    @BOUNDED
    @given(items=st.lists(RECALL_ITEM, max_size=8), max_chars=st.integers(0, 3000))
    def test_recall_markdown_is_bounded_and_holdout_free(self, items: list[dict[str, Any]], max_chars: int) -> None:
        out = render.render_recall_markdown({"ok": True, "items": items}, max_chars=max_chars)
        self.assertLessEqual(len(out), max_chars)
        self.assertFalse(vocabulary.contains_holdout_reference(out))

    @BOUNDED
    @given(rows=st.lists(TRAIL_ROW, min_size=1, max_size=6))
    def test_trail_markdown_has_one_ten_column_row_per_decision(self, rows: list[dict[str, Any]]) -> None:
        out = render.render_trail_markdown(rows)
        self.assertNotIn("\r", out)
        lines = out.split("\n")
        table = [line for line in lines if line.startswith("| ") and not line.startswith("| Time")]
        self.assertEqual(len(table), len(rows))
        for line in table:
            unescaped = sum(1 for i, ch in enumerate(line) if ch == "|" and (i == 0 or line[i - 1] != "\\"))
            self.assertEqual(unescaped, 11, line)


FINITE_POSITIVE = st.one_of(st.integers(1, 10**6), st.floats(min_value=0.001, max_value=1e6, allow_nan=False))
PERCENT = st.one_of(st.integers(0, 100), st.floats(min_value=0, max_value=100, allow_nan=False))
CODE_HEALTH_HOOK = st.fixed_dictionaries(
    {"name": st.text(alphabet="abcdefgh-", min_size=1, max_size=12).filter(lambda s: s.strip("-")),
     "kind": st.just("code_health"), "command": st.just("python3 tools/code_health_check.py"),
     "optional": st.booleans()},
    optional={"max_crap": FINITE_POSITIVE, "max_clone_percent": PERCENT, "changed_only": st.booleans()},
)
BAD_CRAP = st.one_of(st.booleans(), st.integers(max_value=0), st.just(math.nan), st.just(math.inf),
                     st.just(-math.inf), st.floats(max_value=0), st.text(max_size=3))
BAD_PERCENT = st.one_of(st.booleans(), st.integers(101, 10**6), st.integers(max_value=-1), st.just(math.nan),
                        st.just(math.inf), st.floats(min_value=100.001, allow_infinity=False), st.text(max_size=3))
MANIFEST_PATH = st.lists(st.text(alphabet="abcxyz_-.0189", min_size=1, max_size=8).filter(lambda s: s not in (".", "..")),
                         min_size=1, max_size=4).map("/".join)
MUTATION_HOOK = st.fixed_dictionaries(
    {"name": st.text(alphabet="abcdefgh-", min_size=1, max_size=12).filter(lambda s: s.strip("-")),
     "kind": st.just("mutation"), "command": st.just("python3 tools/mutation_check.py"), "optional": st.booleans()},
    optional={"manifest_path": MANIFEST_PATH, "min_kill_rate": PERCENT, "max_mutants": st.integers(1, 10**6),
              "changed_only": st.booleans()},
)
BAD_MUTANTS = st.one_of(st.booleans(), st.integers(max_value=0), st.floats(allow_nan=True), st.text(max_size=3))
BAD_PATH = st.one_of(st.sampled_from(["", "/a", "a/", "a//b", "./a", "a/../b", "a\\b", "a*", "a?", "[a]", "a`b", " a",
                                      "a ", "a\tb", "a\nb", "a\x00b"]),
                     MANIFEST_PATH.map(lambda p: p + "/"), MANIFEST_PATH.map(lambda p: "/" + p))
PROBE = st.fixed_dictionaries(
    {"name": st.text(alphabet="abcdef-", min_size=1, max_size=10).filter(lambda s: s.strip()),
     "command": st.sampled_from(["true", "python3 -V"]), "negative_command": st.sampled_from(["false", "exit 3"])},
    optional={"timeout": st.integers(1, 600), "description": st.text(max_size=20),
              "exit_code": st.integers(1, 125), "verified_commit": st.text(alphabet="0123456789abcdef", min_size=40,
                                                                           max_size=40)},
)


MANIFEST_FIELDS = st.fixed_dictionaries({}, optional={
    "repo": NAME, "stack": st.lists(st.sampled_from(["python", "node", "go"]), max_size=2, unique=True),
    "hooks": st.lists(st.fixed_dictionaries({"name": NAME, "kind": st.sampled_from(["static_check", "architecture"]),
                                             "command": NAME}), max_size=3, unique_by=lambda h: h["name"]),
    "setup_timeout": st.integers(1, 1800), "pure_core_globs": st.lists(REL_PATH, max_size=3),
    "discovered_surfaces": st.fixed_dictionaries({"routes": st.lists(NAME, max_size=2)}),
    "base_commit": st.none(),
})
V3_ONLY_FIELDS: dict[str, Any] = {"watched_files": ["Makefile"], "runtime": {"runner": "host"},
                                  "setup_steps": [{"cwd": ".", "argv": ["make"]}]}


def _shuffled(fields: dict[str, Any], rnd: Any, *, schema_version: int) -> dict[str, Any]:
    """A valid manifest of ``fields`` plus the required keys, in a random key order."""
    full = {"schema_version": schema_version, "phases": {k: ["true"] for k in harness_schema.PHASE_KEYS},
            "feature_map": [{"id": "a", "paths": ["x"]}], **fields}
    keys = list(full)
    rnd.shuffle(keys)
    return {k: full[k] for k in keys}


class TestHarnessProperties(unittest.TestCase):
    @BOUNDED
    @given(path=REL_PATH, top=SEGMENT)
    def test_glob_star_never_crosses_a_slash_and_double_star_does(self, path: str, top: str) -> None:
        self.assertTrue(harness.glob_matches(path, path))
        self.assertTrue(harness.glob_matches("**", path))
        self.assertTrue(harness.glob_matches(f"{top}/**", f"{top}/{path}"))
        self.assertEqual(harness.glob_matches("*", path), "/" not in path)

    @BOUNDED
    @given(hook=CODE_HEALTH_HOOK)
    def test_code_health_hooks_round_trip_through_verify_md(self, hook: dict[str, Any]) -> None:
        valid = harness.validate_hooks([hook])
        self.assertEqual(harness.validate_hooks(valid), valid)
        md = harness.render_verify_md({"hooks": valid})
        parsed, _ = harness.effective_hooks_and_phases(None, harness.split_sections(md))
        self.assertEqual(harness.validate_hooks(parsed), [{k: v for k, v in valid[0].items() if k != "description"}])

    @BOUNDED
    @given(bad=BAD_CRAP, key=st.sampled_from(["max_crap", "max_clone_percent"]), percent=BAD_PERCENT)
    def test_invalid_code_health_thresholds_fail_closed(self, bad: Any, key: str, percent: Any) -> None:
        base = {"name": "h", "kind": "code_health", "command": "true"}
        with self.assertRaises(ValueError):
            harness.validate_hooks([{**base, key: bad if key == "max_crap" else percent}])
        with self.assertRaises(ValueError):
            harness.validate_hooks([{**base, "kind": "static_check", key: 5}])

    @BOUNDED
    @given(hook=MUTATION_HOOK)
    def test_mutation_hooks_round_trip_through_verify_md(self, hook: dict[str, Any]) -> None:
        valid = harness.validate_hooks([hook])
        self.assertEqual(harness.validate_hooks(valid), valid)
        md = harness.render_verify_md({"hooks": valid})
        parsed, _ = harness.effective_hooks_and_phases(None, harness.split_sections(md))
        self.assertEqual(harness.validate_hooks(parsed), valid)
        self.assertEqual(harness._mutation_loosening(valid[0], valid[0]), [])

    @BOUNDED
    @given(rate=BAD_PERCENT, mutants=BAD_MUTANTS, path=BAD_PATH)
    def test_invalid_mutation_metadata_fails_closed(self, rate: Any, mutants: Any, path: str) -> None:
        base = {"name": "m", "kind": "mutation", "command": "true"}
        for key, bad in (("min_kill_rate", rate), ("max_mutants", mutants), ("manifest_path", path)):
            with self.assertRaises(ValueError, msg=(key, bad)):
                harness.validate_hooks([{**base, key: bad}])
            with self.assertRaises(ValueError):
                harness.validate_hooks([{**base, "kind": "code_health", key: 5}])

    @BOUNDED
    @given(probes=st.lists(PROBE, max_size=4, unique_by=lambda p: p["name"].strip()))
    def test_sensitivity_probes_validate_idempotently(self, probes: list[dict[str, Any]]) -> None:
        valid = harness.validate_sensitivity_probes(probes)
        self.assertEqual(harness.validate_sensitivity_probes(valid), valid)
        self.assertEqual([p["name"] for p in valid], [p["name"].strip() for p in probes])
        if valid:
            with self.assertRaises(ValueError):
                harness.validate_sensitivity_probes([*valid, valid[0]])

    @BOUNDED
    @given(fields=MANIFEST_FIELDS, order=st.randoms(use_true_random=False))
    def test_migrating_a_v3_manifest_only_bumps_schema_version(self, fields: dict[str, Any], order: Any) -> None:
        manifest = _shuffled({**fields, **V3_ONLY_FIELDS}, order, schema_version=3)
        self.assertEqual(harness_schema.validate_manifest(manifest), [])
        out = harness_schema.migrate_manifest(manifest)
        self.assertEqual(list(out.items()), list({**manifest, "schema_version": 4}.items()))
        self.assertEqual(harness_schema.migrate_manifest(out), out)
        self.assertEqual(harness_schema.validate_manifest(out), [])

    @BOUNDED
    @given(fields=MANIFEST_FIELDS, argv=st.lists(NAME, min_size=1, max_size=3), order=st.randoms(use_true_random=False))
    def test_migrating_a_v2_manifest_keeps_every_other_key_verbatim(self, fields: dict[str, Any], argv: list[str],
                                                                    order: Any) -> None:
        manifest = _shuffled({**fields, "setup_command": argv}, order, schema_version=2)
        out = harness_schema.migrate_manifest(manifest)
        kept = [k for k in out if k not in ("setup_steps", "runtime")]
        self.assertEqual(kept, [k for k in manifest if k != "setup_command"])
        self.assertEqual({k: out[k] for k in kept}, {**{k: v for k, v in manifest.items() if k != "setup_command"},
                                                     "schema_version": 4})
        self.assertEqual((out["setup_steps"], out["runtime"]), ([{"cwd": ".", "argv": argv}], {"runner": "host"}))
        self.assertEqual(harness_schema.migrate_manifest(out), out)
        self.assertEqual(harness_schema.validate_manifest(out), [])

    @BOUNDED
    @given(waivers=GAP_WAIVERS, data=st.data())
    def test_gap_waiver_loosening_is_monotone(self, waivers: list[dict[str, Any]], data: Any) -> None:
        canon = harness_loosening.canonical_gap_waivers
        loosening = harness_loosening.gap_waiver_loosening
        base = canon({"stack": list(GAP_WAIVER_STACKS), "gap_waivers": waivers})
        self.assertIsInstance(base, list)
        self.assertEqual(loosening(base, base), [])
        tightened = []
        for waiver in waivers:
            if not data.draw(st.booleans()):
                continue  # removed
            out = {**waiver, "reason": data.draw(st.sampled_from(["r", "edited reason"]))}
            if "paths" in out:
                out["paths"] = data.draw(st.lists(st.sampled_from(out["paths"]), min_size=1, unique=True))
            if "stack" not in out and data.draw(st.booleans()):
                out["stack"] = data.draw(st.sampled_from(GAP_WAIVER_STACKS))  # narrow all-stacks -> one stack
            tightened.append(out)
        self.assertEqual(loosening(base, canon({"stack": list(GAP_WAIVER_STACKS), "gap_waivers": tightened}) if tightened else []), [])
        covered = {(w["gap"], w.get("stack")) for w in waivers}
        gap = data.draw(st.sampled_from(vocabulary.GAP_IDS))
        stack = data.draw(st.sampled_from([None, *GAP_WAIVER_STACKS]))
        if (gap, stack) in covered or (gap, None) in covered:
            return
        label = f"{gap}@{stack}" if stack else gap
        live = [*base, {"gap": gap, **({"stack": stack} if stack else {})}]
        self.assertIn((label, f"adds gap waiver '{label}'"), loosening(base, live))

    @BOUNDED
    @given(cc=st.integers(1, 500), low=st.floats(0, 1), high=st.floats(0, 1))
    def test_crap_is_cc_when_covered_or_unknown_and_never_grows_with_coverage(self, cc: int, low: float,
                                                                              high: float) -> None:
        low, high = sorted((low, high))
        self.assertEqual((crap_check.crap(cc, 1.0), crap_check.crap(cc, None)), (cc, cc))
        self.assertGreaterEqual(crap_check.crap(cc, low), crap_check.crap(cc, high))
        self.assertGreaterEqual(crap_check.crap(cc, high), cc)

    @BOUNDED
    @given(base=st.lists(JSON_VALUES, max_size=6), data=st.data())
    def test_baseline_ratchet_is_shrink_only(self, base: list[Any], data: Any) -> None:
        kept = [entry for entry in base if data.draw(st.booleans())]
        self.assertEqual(baseline_ratchet.ratchet_additions(base, data.draw(st.permutations(kept))), 0)
        seen = {baseline_ratchet.canonical(entry) for entry in base}
        added = data.draw(JSON_VALUES.filter(lambda e: baseline_ratchet.canonical(e) not in seen))
        self.assertEqual(baseline_ratchet.ratchet_additions(base, [*kept, added]), 1)
        if base:
            self.assertEqual(baseline_ratchet.ratchet_additions(base, [*base, base[0]]), 1)


STATEFUL_LINES = st.sampled_from([
    "class JobState(Enum):", "TRANSITIONS = {}", "def transition(s):", "export enum RunStatus { A }",
    "const nextState = (s) => s;", "type ConnPhase int", "var stepTransitions = map[int]int{}", "func SetState() {}",
    "pub enum TaskStage { A }", "static TRANSITIONS: u8 = 0;", "fn apply_event() {}", "x = 1", "# MARKER_TEXT", "",
])
STATEFUL_PATH = st.builds(
    lambda d, n, e: f"{d}/{n}.{e}", st.sampled_from(["src", "fsm", "pkg/raft", "lib/clock", "tests", "app"]),
    st.sampled_from(["job", "order_lock", "ledger", "util", "StateMachine", "test_x", "blockchain"]),
    st.sampled_from(["py", "ts", "mjs", "go", "rs", "tsx", "md"]),
)
STATEFUL_TEXTS = st.dictionaries(STATEFUL_PATH, st.lists(STATEFUL_LINES, max_size=6).map("\n".join), max_size=8)


class TestStatefulCoreProperties(unittest.TestCase):
    """`stateful_core_report`: deterministic, permutation-invariant, a partition of the flagged files."""

    @staticmethod
    def _report(texts: dict[str, str], **kw: Any) -> dict[str, Any]:
        args: dict[str, Any] = {"formal_hooks": [], "waivers": [], "unhonored": [], "scanned": len(texts),
                                "truncated": False}
        return harness_stateful.stateful_core_report(texts, **{**args, **kw})

    @BOUNDED
    @given(texts=STATEFUL_TEXTS, data=st.data())
    def test_report_partitions_flagged_files_deterministically(self, texts: dict[str, str], data: Any) -> None:
        sc = harness_stateful
        hooks = [("m", data.draw(st.lists(st.sampled_from(["src/**", "pkg/**", "*/job.*"]), min_size=1, max_size=2)))]
        waivers = data.draw(st.lists(st.fixed_dictionaries(
            {"gap": st.sampled_from(["formal_spec", "mutation"])},
            optional={"stack": st.sampled_from(["python", "go", "js_ts", "rust"]), "paths": st.just(["fsm/**"])},
        ), max_size=2))
        report = self._report(texts, formal_hooks=hooks, waivers=waivers)
        shuffled = dict(data.draw(st.permutations(list(texts.items()))))
        self.assertEqual(json.dumps(self._report(shuffled, formal_hooks=hooks, waivers=waivers)), json.dumps(report))
        flagged = {p for p, t in texts.items() if (stack := sc.stateful_stack(p))
                   and sc.stateful_flagged(sc.stateful_signals(p, stack, t))}
        buckets = [[e["path"] for e in report[k]] for k in ("gaps", "covered", "waived")]
        for paths in buckets:
            self.assertEqual(paths, sorted(paths))
        self.assertEqual(sorted(p for paths in buckets for p in paths), sorted(flagged))
        self.assertNotIn("MARKER_TEXT", json.dumps(report))
        self.assertEqual((report["schema_version"], report["severity"], report["blocking"]), (1, "advisory", False))
        everything = self._report(texts, formal_hooks=[("all", ["**"])], waivers=waivers)
        self.assertEqual((everything["gaps"], everything["waived"]), ([], []))
        self.assertEqual(sorted(e["path"] for e in everything["covered"]), sorted(flagged))

    @BOUNDED
    @given(path=st.text(max_size=40), text=st.text(max_size=200))
    def test_eligibility_and_signals_never_raise(self, path: str, text: str) -> None:
        stack = harness_stateful.stateful_stack(path)
        self.assertIn(stack, (None, "python", "js_ts", "go", "rust"))
        for kind in ("python", "js_ts", "go", "rust"):
            signals = harness_stateful.stateful_signals(path, kind, text)
            order = [harness_stateful.SIGNAL_ORDER.index(s["signal"]) for s in signals]
            self.assertEqual(order, sorted(set(order)))


DEAD_CANDIDATES = st.lists(st.fixed_dictionaries({"feature": SEGMENT, "glob": REL_PATH}), max_size=8)


class TestResolveDeadGlobsProperties(unittest.TestCase):
    @BOUNDED
    @given(candidates=DEAD_CANDIDATES, truncated=st.booleans(), verified=st.booleans(),
           matched=st.lists(REL_PATH, max_size=4))
    def test_unmatched_candidates_are_exactly_dead_or_unverified_never_both(
        self, candidates: list[dict[str, str]], truncated: bool, verified: bool, matched: list[str],
    ) -> None:
        out = harness_schema.resolve_dead_globs(candidates, scan_truncated=truncated, verified_complete=verified,
                                                matched_globs=matched)
        remaining = [c for c in candidates if c["glob"] not in matched]
        self.assertEqual(out["dead"] + out["unverified"], remaining)
        self.assertEqual(out["scan_truncated"], truncated)
        complete = not truncated or verified
        self.assertEqual(out["unverified"], [] if complete else remaining)
        self.assertEqual(out["dead"], remaining if complete else [])
        self.assertEqual(bool(out["warnings"]), bool(out["unverified"]))
        for warning in out["warnings"]:
            self.assertIn("dead_globs / orphaned_globs", warning)
            for glob in sorted({c["glob"] for c in remaining})[:5]:
                self.assertIn(f"`{glob}`", warning)


VENDORS = st.sampled_from(["anthropic", "openai", "google", "mistral", "unknown-lab", None])
LANE = st.fixed_dictionaries({
    "status": st.sampled_from(["done", "running", "todo", "blocked"]),
    "verdict": st.sampled_from(["pass", "reject", "fail", "inconclusive", "weird", None, ""]),
    "vendor": VENDORS,
})


class TestPanelVerdictProperties(unittest.TestCase):
    @BOUNDED
    @given(lanes=st.lists(LANE, max_size=5), seed=st.randoms(use_true_random=False))
    def test_consensus_is_fail_closed_and_order_independent(self, lanes: list[dict[str, Any]], seed: Any) -> None:
        out = verification.aggregate_panel_verdicts(lanes)
        self.assertEqual(out["merge_allowed"], out["consensus"] == "pass")
        if any(lane["verdict"] in ("reject", "fail") for lane in lanes):
            self.assertEqual(out["consensus"], "reject")
        if out["consensus"] == "pass":
            self.assertGreaterEqual(len(lanes), 2)
            self.assertTrue(all(lane["status"] == "done" and lane["verdict"] == "pass" for lane in lanes))
            self.assertGreaterEqual(out["distinct_vendor_count"], 2)
        shuffled = list(lanes)
        seed.shuffle(shuffled)
        self.assertEqual(verification.aggregate_panel_verdicts(shuffled)["consensus"], out["consensus"])


workstream_core = _load("metrics.workstream_summary.core")
PANEL_ID = "vp_0123abcdef"
PANEL_LANE = st.fixed_dictionaries({
    "status": st.sampled_from(["done", "running", "ready", "todo", "blocked"]),
    "verdict": st.sampled_from(["pass", "reject", "fail", "inconclusive", None]),
    "vendor": st.sampled_from(["anthropic", "openai", "google", "xai"]),
})


class TestPanelLaneCountProperties(unittest.TestCase):
    @BOUNDED
    @given(lanes=st.lists(PANEL_LANE, min_size=1, max_size=6), spawned=st.integers(min_value=0, max_value=8),
           recorded=st.sampled_from([None, "pass", "reject", "inconclusive"]))
    def test_counts_are_bounded_and_a_pass_has_every_expected_lane_decided(
            self, lanes: list[dict[str, Any]], spawned: int, recorded: Optional[str]) -> None:
        cards = [{"id": f"t_l{i}", "phase": "verify-code", "panel_id": PANEL_ID, "panel_vendor": lane["vendor"],
                  "created_at": 1_790_000_000 + i, **lane} for i, lane in enumerate(lanes)]
        rows = [{"decision": "spawn_verify", "evidence": {"panel_id": PANEL_ID, "expected_lane_count": spawned}}]
        if recorded is not None:
            rows.append({"decision": "verify_panel_consensus", "result": recorded, "ts": "2027-01-01T00:00:00+00:00",
                         "evidence": {"panel_id": PANEL_ID}})
        panel = workstream_core.compute_panels(cards, rows)[PANEL_ID]
        self.assertEqual(panel["expected_lanes"], max(spawned, len(lanes)))
        self.assertTrue(0 <= panel["decided_lanes"] <= panel["expected_lanes"])
        if panel["consensus"] == "pass":
            self.assertEqual(panel["decided_lanes"], panel["expected_lanes"])


class TestWorkstreamModeProperties(unittest.TestCase):
    @BOUNDED
    @given(mode=st.sampled_from(vocabulary.WORKSTREAM_MODES), canonical=st.booleans(), legacy=st.booleans(),
           word=st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=1, max_size=12))
    def test_mode_stamps_parse_only_known_modes(self, mode: str, canonical: bool, legacy: bool, word: str) -> None:
        lines = ([f"- Workstream Mode: `{mode}`"] if canonical else []) + ([f"- Mode: `{mode}`"] if legacy else [])
        parsed = verification.parse_workstream_mode({"body": "\n".join(lines)})
        self.assertEqual(parsed, {"mode": mode, "report_path": None} if lines else None)
        unknown = verification.parse_workstream_mode({"body": f"- Workstream Mode: `{word}`\n- Mode: `{word}`"})
        self.assertEqual(unknown, {"mode": word, "report_path": None} if word in vocabulary.WORKSTREAM_MODES else None)

    @BOUNDED
    @given(lines=st.lists(st.sampled_from([
        "- Mode: `perf`", "- Workstream Mode: `investigate`", " - Mode: `build`", "- Mode: `perf` ", "x- Mode: `perf`",
        "- Mode: `Perf`", "- Mode:`perf`", f"- Local branch target: `f` (base=`main`, head=`{'a' * 40}`)",
        f"- Local branch target: `f` (base=`m`, head=`{'A' * 40}`)", "- Local branch target: `f`", "- Repository: `o/r`",
        "- Investigation report path: `r.md`", "", "prose", "\t- Mode: `perf`"]), max_size=6), eol=st.sampled_from(["\n", "\r\n"]))
    def test_stamp_prefilters_match_the_unfiltered_line_search(self, lines: list[str], eol: str) -> None:
        body = "## Factonio Build Card" + eol + eol.join(lines)
        header = verification._card_header_block(body)
        mode = verification._MODE_LINE_RE.search(header)
        want_mode = mode.group(1) if mode and mode.group(1) in vocabulary.WORKSTREAM_MODES else None
        self.assertEqual((verification.parse_workstream_mode({"body": body}) or {}).get("mode"), want_mode)
        local = verification._LOCAL_TARGET_RE.search(header)
        self.assertEqual((verification.local_target_from_body(body) or {}).get("head_sha"), local and local.group(3))


MODULE_GRAPH = st.dictionaries(st.sampled_from([f"m{i}" for i in range(7)]),
                               st.sets(st.sampled_from([f"m{i}" for i in range(7)]), max_size=3), max_size=7)


CORE_MODULES = ["domain", "models", "util", "app.core", "app.io", "rules"]


def _sources(graph: dict[str, set[str]]) -> dict[str, str]:
    mods = set(graph) | {d for deps in graph.values() for d in deps}
    return {f"{m}.py": "".join(f"import {d}\n" for d in sorted(graph.get(m, ()))) for m in sorted(mods)}


class TestArchitectureBaselineProperties(unittest.TestCase):
    @BOUNDED
    @given(graph=MODULE_GRAPH)
    def test_pure_core_baseline_matches_the_standalone_template(self, graph: dict[str, set[str]]) -> None:
        sources = _sources(graph)
        baseline = harness_profiles.compute_python_architecture_baseline(sources)
        self.assertEqual(baseline, template.analyze(sources))
        self.assertEqual(template.new_violations(template.analyze(sources), baseline), [])
        self.assertEqual(json.loads(json.dumps(baseline, sort_keys=True)), baseline)

    @BOUNDED
    @given(graph=MODULE_GRAPH)
    def test_a_new_cycle_is_always_rejected_by_the_ratchet(self, graph: dict[str, set[str]]) -> None:
        sources = _sources(graph)
        baseline = harness_profiles.compute_python_architecture_baseline(sources)
        grown = {**sources, "zz_a.py": "import zz_b\n", "zz_b.py": "import zz_a\n"}
        found = template.new_violations(template.analyze(grown), baseline)
        self.assertIn("new import cycle: zz_a -> zz_b", found)

    @BOUNDED
    @given(graph=st.dictionaries(st.sampled_from(CORE_MODULES), st.sets(st.sampled_from(CORE_MODULES), max_size=3),
                                 max_size=6),
           io=st.dictionaries(st.sampled_from(CORE_MODULES), st.sampled_from(["socket", "subprocess", "json"]),
                              max_size=4),
           pinned=st.sets(st.sampled_from(CORE_MODULES), max_size=3), auto=st.sampled_from([None, True, False]))
    def test_auto_discover_pure_core_parity_with_the_template(self, graph: dict[str, set[str]], io: dict[str, str],
                                                              pinned: set[str], auto: Any) -> None:
        sources = _sources(graph)
        sources.update({f"{m}.py": sources.get(f"{m}.py", "") + f"import {name}\n" for m, name in io.items()})
        kwargs = {"pure_core_modules": sorted(pinned), "auto_discover_pure_core": auto}
        baseline = harness_profiles.compute_python_architecture_baseline(sources, **kwargs)
        self.assertEqual(baseline, template.analyze(sources, sorted(pinned), False, auto))
        self.assertEqual(baseline["auto_discover_pure_core"], not pinned if auto is None else auto)
        # A pure-core module added after the baseline is checked exactly when discovery is on.
        grown = {**sources, "domain_new/domain.py": "import socket\n"}
        current = template.analyze(grown, baseline["pure_core_modules"], False, baseline["auto_discover_pure_core"])
        found = "new I/O import in pure-core module domain_new.domain: socket" in template.new_violations(current, baseline)
        self.assertEqual(found, baseline["auto_discover_pure_core"])

    @BOUNDED
    @given(stack=st.lists(st.sampled_from(["python", "node", "go", "rust", "ruby", "make"]), max_size=4))
    def test_stack_profiles_are_ordered_and_never_empty(self, stack: list[str]) -> None:
        profiles = harness_profiles.detect_stack_profiles(stack, set())
        order = [p.id for p in harness_profiles.STACK_PROFILES]
        self.assertTrue(profiles)
        self.assertEqual(profiles, sorted(profiles, key=order.index))
        self.assertEqual(profiles == ["generic"], not set(stack) & {"python", "node", "go", "rust", "ruby"})


WS_CHARS = st.text(alphabet="ab./\\*?[]!# '\"\x00\x1f-", max_size=24)
WS_ITEM = st.one_of(WS_CHARS, st.integers(), st.none(), st.lists(st.text(max_size=3), max_size=2))
LOCKFILES = [name for name, _ in harness_profiles.NODE_LOCKFILES] + [
    "uv.lock", "poetry.lock", "Pipfile.lock", "Pipfile", "pyproject.toml", "README.md"]


class TestWorkspaceDetectionProperties(unittest.TestCase):
    def _assert_safe(self, pattern: str, literal: bool = False) -> None:
        self.assertTrue(pattern and not pattern.startswith("/") and "\\" not in pattern)
        self.assertLessEqual(len(pattern), harness_profiles.MAX_PATTERN_LEN)
        self.assertFalse(any(ord(c) < 32 or ord(c) == 127 for c in pattern))
        self.assertFalse(set(pattern.split("/")) & {"", ".", ".."})
        wild = sum(pattern.count(c) for c in "*?[]")
        self.assertLessEqual(wild, 0 if literal else harness_profiles.MAX_PATTERN_WILDCARDS)

    @BOUNDED
    @given(items=st.lists(WS_ITEM, max_size=12), wrap=st.booleans())
    def test_workspace_patterns_are_always_safe_and_bounded(self, items: list[Any], wrap: bool) -> None:
        pkg = {"workspaces": {"packages": items} if wrap else items}
        includes, excludes = harness_profiles.parse_package_json_workspaces(pkg)
        cargo = harness_profiles.parse_cargo_workspaces({"workspace": {"members": items, "exclude": items}})
        yaml_text = "packages:\n" + "".join(f"  - {i}\n" for i in items if isinstance(i, str) and "\n" not in i)
        pnpm = harness_profiles.parse_pnpm_workspace_yaml(yaml_text)
        for pattern in [*includes, *excludes, *cargo[0], *cargo[1], *pnpm[0], *pnpm[1]]:
            self._assert_safe(pattern)
        go_text = "use (\n" + "".join(f"{i}\n" for i in items if isinstance(i, str) and "\n" not in i) + ")\n"
        for path in harness_profiles.parse_go_work_uses(go_text):
            self._assert_safe(path, literal=True)
        self.assertLessEqual(len(includes) + len(excludes), harness_profiles.MAX_WORKSPACE_PATTERNS)

    @BOUNDED
    @given(text=st.text(alphabet="include()'\":/*$\\., \t\nab", max_size=80))
    def test_gradle_settings_includes_are_always_safe_literals(self, text: str) -> None:
        paths = harness_profiles.parse_gradle_settings_includes(text)
        for path in paths:
            self._assert_safe(path, literal=True)
            self.assertFalse(set(path) & set("$:'\" \t"))
        self.assertEqual(paths, sorted(set(paths), key=paths.index))
        self.assertEqual(paths, harness_profiles.parse_gradle_settings_includes(text))

    @BOUNDED
    @given(modules=st.lists(st.lists(st.text(alphabet="abz09_-", min_size=1, max_size=4), min_size=1, max_size=3),
                            max_size=6), groovy=st.booleans(), quote=st.sampled_from(["'", '"']))
    def test_gradle_literal_includes_round_trip(self, modules: list[list[str]], groovy: bool, quote: str) -> None:
        args = [f"{quote}:{':'.join(parts)}{quote}" for parts in modules]
        text = f"include {', '.join(args)}\n" if groovy else "include(\n" + ",\n".join(args) + "\n)\n"
        expected = list(dict.fromkeys("/".join(parts) for parts in modules))
        self.assertEqual(harness_profiles.parse_gradle_settings_includes(text), expected)

    @BOUNDED
    @given(dirs=st.lists(REL_PATH, max_size=10), patterns=st.lists(st.sampled_from(
        ["*", "**", "a*/**", "b?/*", "**/c*", "abc", "a/**/b"]), max_size=3))
    def test_discovered_packages_are_sorted_backed_and_excluded(self, dirs: list[str], patterns: list[str]) -> None:
        files = {f"{d}/package.json" for d in dirs}
        found = harness_profiles.discover_workspace_packages(files, "package.json", patterns)
        self.assertEqual(found, sorted(set(found)))
        self.assertTrue(all(f"{d}/package.json" in files for d in found))
        self.assertEqual(harness_profiles.discover_workspace_packages(files, "package.json", patterns, patterns), [])

    @BOUNDED
    @given(items=st.lists(st.text(alphabet="ab/*!#,'\" []{}:-", max_size=12), max_size=8), flow=st.booleans())
    def test_quoted_pnpm_items_round_trip_like_package_json(self, items: list[str], flow: bool) -> None:
        quoted = ["'" + item.replace("'", "''") + "'" for item in items]
        text = (f"packages: [{', '.join(quoted)}]  # c\n" if flow
                else "packages:\n" + "".join(f"  - {q}  # c\n" for q in quoted))
        self.assertEqual(harness_profiles.parse_pnpm_workspace_yaml(text),
                         harness_profiles.parse_package_json_workspaces({"workspaces": items}))

    @BOUNDED
    @given(files=st.sets(st.sampled_from(LOCKFILES), max_size=6), field=st.one_of(
        st.none(), st.integers(), st.text(max_size=12), st.sampled_from(["pnpm@9", "yarn@4+sha", "bun", "npm@10"])))
    def test_package_manager_selection_is_total_and_deterministic(self, files: set[str], field: Any) -> None:
        manager, locked = harness_profiles.detect_node_package_manager(files, {"packageManager": field})
        self.assertIn(manager, harness_profiles.NODE_MANAGERS)
        self.assertEqual(locked, bool(files & {n for n, _ in harness_profiles.NODE_LOCKFILES}))
        self.assertEqual((manager, locked), harness_profiles.detect_node_package_manager(set(files),
                                                                                          {"packageManager": field}))
        self.assertIn(harness_profiles.node_script_command(manager, "test"), harness_profiles.NODE_TEST_COMMANDS)
        setup = harness_profiles.detect_python_setup_command(files)
        has_python = bool(files & {"uv.lock", "poetry.lock", "Pipfile.lock", "Pipfile", "pyproject.toml"})
        self.assertEqual(setup is not None, has_python)


IDENT = st.text(alphabet="abcdefghijklmnopqrstuvwxyz_", min_size=1, max_size=8).filter(
    lambda s: s not in formal._QUINT_RESERVED)
TRACE_VALUE = st.one_of(st.booleans(), st.integers(-1000, 1000), st.text(alphabet="abcxyz -_.", max_size=8),
                        st.lists(st.integers(0, 9), max_size=4))
TRACE_STEP = st.tuples(st.sampled_from(["t1", "t2", "t3"]), st.sampled_from(["init", "add", "drop"]),
                       st.dictionaries(IDENT, TRACE_VALUE, max_size=4))
DRIFT_ITEM = st.fixed_dictionaries({
    "file": st.sampled_from(["verification.py", "vocabulary.py", "a/b.py"]),
    "classification": st.sampled_from(list(formal.FORMAL_DRIFT_CLASSES)),
    "summary": st.just("changed"),
    "evidence": st.just("spec.md line 4"),
    "replayed_against_code": st.booleans(),
})
FLAG = st.sampled_from([True, False, None])
HIGH_RISK_FILE = st.sampled_from([".factonio/harness.json", ".github/workflows/ci.yml", "pyproject.toml",
                                  "store_kanban.py", "eval_skills.py", "commands.py", "dashboard/x.py",
                                  "desktop/plugin.js", "lib/auth.py", "db/schema.sql"])
PANEL_LANE = st.one_of(
    st.tuples(st.sampled_from(["openai", "anthropic", "google", "unknown"]), st.just("done"),
              st.sampled_from(["pass", "reject", "inconclusive"])),
    st.tuples(st.sampled_from(["openai", "anthropic", "google", "unknown"]), st.just("running"), st.just("pending")),
)


def _eligible_fast_path(**over: Any) -> dict[str, Any]:
    return {"enabled": True, "rigor": "standard", "changed_files": ["validators.py"],
            "pure_core_globs": ["*.py", "**"], "required_hooks": [{"name": "a", "kind": "architecture"},
                                                                  {"name": "p", "kind": "property_test"}],
            "hook_results": [{"name": "a", "ok": True}, {"name": "p", "ok": True}],
            "mechanical_checks_result": dict.fromkeys(formal.MECHANICAL_CHECKS_FLAGS, True), "holdout_scenarios": [],
            "has_ui": False, "formal_specs_in_sync": True, **over}


class TestFormalVerificationProperties(unittest.TestCase):
    @BOUNDED
    @given(steps=st.lists(TRACE_STEP, min_size=1, max_size=12))
    def test_valid_traces_round_trip_and_reordering_fails_closed(self, steps: list[Any]) -> None:
        seqs: dict[str, int] = {}
        records = []
        for trace_id, event, state in steps:
            seqs[trace_id] = seqs.get(trace_id, 0) + 1
            records.append({"seq": seqs[trace_id], "trace_id": trace_id, "event": event, "state": state})
        raw = "".join(json.dumps(r) + "\n" for r in records)
        parsed = formal.parse_and_validate_trace(raw)
        self.assertEqual((parsed["record_count"], parsed["trace_count"]), (len(records), len(seqs)))
        flat = [(r["trace_id"], r["seq"], r["event"], r["state"]) for recs in parsed["traces"].values() for r in recs]
        self.assertEqual(sorted(flat, key=repr), sorted(((r["trace_id"], r["seq"], r["event"], r["state"])
                                                         for r in records), key=repr))
        broken = [dict(r) for r in records]
        broken[-1]["seq"] += 1
        with self.assertRaises(ValueError):
            formal.parse_and_validate_trace("".join(json.dumps(r) + "\n" for r in broken))

    @BOUNDED
    @given(items=st.lists(DRIFT_ITEM, max_size=6), updated=FLAG, checked=FLAG, reproved=FLAG, traced=FLAG)
    def test_drift_gate_never_advances_past_a_bug_or_a_missing_proof(self, items: list[dict[str, Any]], updated: Any,
                                                                     checked: Any, reproved: Any, traced: Any) -> None:
        res = formal.classify_formal_drift(items, model_updated_from_code=updated, model_check_passed=checked,
                                           reproved_mutation_ok=reproved, trace_validation_passed=traced)
        self.assertEqual(sum(res["counts"].values()), len(items))
        self.assertEqual(len(res["model_drift_items"]) + len(res["bug_candidate_items"]) + res["counts"]["no_effect"],
                         len(items))
        if res["can_advance_sync_commit"]:
            self.assertEqual(res["bug_candidate_items"], [])
            self.assertTrue(checked is True and reproved is True and traced is True)
            self.assertTrue(updated is True or not res["model_drift_items"])
        self.assertEqual(res["can_advance_sync_commit"], not res["blocking_reasons"])

    @BOUNDED
    @given(extra=st.lists(HIGH_RISK_FILE, min_size=1, max_size=3), rigor=st.sampled_from(["standard", "high"]),
           scenarios=st.lists(st.fixed_dictionaries({"executable": FLAG}), max_size=3))
    def test_escalation_is_monotonic_and_mechanical_checks_always_runs(self, extra: list[str], rigor: str,
                                                             scenarios: list[dict[str, Any]]) -> None:
        base = formal.evaluate_verification_fast_path(**_eligible_fast_path())
        self.assertEqual((base["diff_mode"], base["exploratory_checks_required"]), ("fast_path", False))
        res = formal.evaluate_verification_fast_path(**_eligible_fast_path(
            changed_files=["validators.py", *extra], rigor=rigor, holdout_scenarios=scenarios))
        self.assertEqual(res["diff_mode"], "full")
        self.assertTrue(res["mechanical_checks_required"])
        self.assertTrue(res["exploratory_checks_required"])
        self.assertTrue({h["file"] for h in res["high_risk_files"]} >= set(extra))
        holdouts_only = formal.evaluate_verification_fast_path(**_eligible_fast_path(holdout_scenarios=scenarios))
        self.assertEqual(holdouts_only["diff_mode"], "fast_path")
        self.assertEqual(holdouts_only["exploratory_checks_required"], bool(scenarios))

    @BOUNDED
    @given(inventory=st.one_of(st.none(), st.text(max_size=3), st.integers(),
                               st.lists(st.one_of(st.fixed_dictionaries({"executable": FLAG}), st.text(max_size=2),
                                                  st.none()), min_size=1, max_size=4)))
    def test_any_hidden_scenario_or_unclassified_inventory_requires_behavior_check(self, inventory: Any) -> None:
        res = formal.evaluate_verification_fast_path(**_eligible_fast_path(holdout_scenarios=inventory))
        self.assertEqual((res["diff_mode"], res["exploratory_checks_required"]), ("fast_path", True))
        self.assertTrue(res["blackbox_escalation_reasons"])

    @BOUNDED
    @given(missing=st.sets(st.sampled_from(formal.MECHANICAL_CHECKS_FLAGS[2:]), min_size=1),
           bad=st.sampled_from([None, False, 1, "true"]))
    def test_a_missing_or_non_true_canonical_mechanical_checks_flag_never_earns_the_fast_path(
            self, missing: set[str], bad: Any) -> None:
        full = dict.fromkeys(formal.MECHANICAL_CHECKS_FLAGS, True)
        for checks in ({k: v for k, v in full.items() if k not in missing}, {**full, **dict.fromkeys(missing, bad)}):
            res = formal.evaluate_verification_fast_path(**_eligible_fast_path(mechanical_checks_result=checks))
            self.assertEqual((res["diff_mode"], res["exploratory_checks_required"]), ("full", True))

    @BOUNDED
    @given(values=st.lists(st.text(alphabet="abcdef", max_size=4), max_size=6))
    def test_set_literals_are_order_and_duplicate_invariant(self, values: list[str]) -> None:
        lit = formal.quint_literal(values, as_set=True)
        self.assertEqual(lit, formal.quint_literal(sorted(set(values), reverse=True), as_set=True))
        self.assertTrue(lit.startswith("Set(") and lit.endswith(")"))

    @BOUNDED
    @given(lanes=st.lists(PANEL_LANE, max_size=4))
    def test_aggregate_panel_verdicts_satisfies_the_formal_model_invariants(self, lanes: list[Any]) -> None:
        tool = _load_formal_tool()
        result = verification.aggregate_panel_verdicts(
            [{"vendor": v, "status": s, "verdict": b if s == "done" else None} for v, s, b in lanes])
        st_ = tool._panel_state(result)
        self.assertEqual(st_["merge_allowed"], st_["consensus"] == "pass")
        if st_["consensus"] == "pass":
            self.assertTrue(st_["lane_count"] >= 2 and st_["distinct_vendor_count"] >= 2)
            self.assertEqual(st_["completed_count"], st_["lane_count"])
        if st_["reject_count"]:
            self.assertEqual(st_["consensus"], "reject")
        if st_["inconclusive_count"] or st_["pending_count"]:
            self.assertFalse(st_["merge_allowed"])
        self.assertEqual(st_["lane_count"], st_["pass_count"] + st_["reject_count"] + st_["inconclusive_count"]
                         + st_["pending_count"])
        self.assertEqual(st_["distinct_vendor_count"], len(st_["known_vendors"]))
        if st_["has_disagreement"]:
            self.assertNotEqual(st_["consensus"], "pass")


def _load_starter_emitter() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(
        "_starter_emitter", ROOT / "src" / "factonio" / "harness" / "templates" / "formal" /
        "factonio_starter_trace_emitter.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


starter_emitter = _load_starter_emitter()
_EMIT_TEXT = st.text(alphabet=st.characters(min_codepoint=0x20, max_codepoint=0x7E, blacklist_characters='"\\'),
                     max_size=10)
EMIT_VALUE = st.one_of(st.booleans(), st.integers(-(2**53 - 1), 2**53 - 1), _EMIT_TEXT,
                       st.lists(st.integers(-5, 5), max_size=3), st.lists(st.booleans(), max_size=3),
                       st.lists(_EMIT_TEXT, max_size=3))
EMIT_FIELDS = st.dictionaries(IDENT, EMIT_VALUE, max_size=4)
EMIT_STEP = st.tuples(st.sampled_from(["t1", "t2.a", "t-3:x"]), st.sampled_from(["start", "finish", "x_y"]),
                      EMIT_FIELDS, EMIT_FIELDS)
BAD_EMIT_VALUE = st.one_of(
    st.floats(allow_nan=True), st.none(), st.dictionaries(IDENT, st.integers(), max_size=2),
    st.integers(min_value=2**53), st.integers(max_value=-(2**53)),
    st.tuples(_EMIT_TEXT, st.sampled_from(['"', "\\", "\n", "\x7f", "\x00", "\u00e9"]), _EMIT_TEXT).map("".join),
    st.tuples(st.integers(), _EMIT_TEXT).map(list), st.tuples(st.booleans(), st.integers()).map(list),
    st.lists(st.lists(st.integers(), max_size=1), min_size=1, max_size=2),
)


class TestFormalStarterEmitterProperties(unittest.TestCase):
    """The Python starter emitter writes canonical, schema-valid JSONL and fails closed on any unsupported value."""

    @BOUNDED
    @given(steps=st.lists(EMIT_STEP, min_size=1, max_size=10))
    def test_output_is_canonical_schema_valid_and_sequenced_per_trace(self, steps: list[Any]) -> None:
        out = io.StringIO()
        emitter = starter_emitter.TraceEmitter(out)
        expected: list[tuple[str, int, str, dict[str, Any]]] = []
        seqs: dict[str, int] = {}
        for trace_id, event, state, args in steps:
            if trace_id not in seqs:
                emitter.emit(trace_id, "init", state)
                seqs[trace_id] = 1
                expected.append((trace_id, 1, "init", {}))
            emitter.emit(trace_id, event, state, args)
            seqs[trace_id] += 1
            expected.append((trace_id, seqs[trace_id], event, args))
        lines = out.getvalue().splitlines()
        for line in lines:
            self.assertEqual(line, json.dumps(json.loads(line), sort_keys=True, separators=(",", ":")))
            self.assertNotIn("ts", json.loads(line))
        self.assertTrue(out.getvalue().endswith("\n"))
        parsed = formal.parse_and_validate_trace(out.getvalue())
        self.assertEqual(parsed["record_count"], len(expected))
        records = [json.loads(line) for line in lines]
        self.assertEqual([(r["trace_id"], r["seq"], r["event"], r.get("args", {})) for r in records], expected)
        self.assertTrue(all(r.get("args") != {} for r in records))

    @BOUNDED
    @given(bad=BAD_EMIT_VALUE, where=st.sampled_from(["state", "args"]))
    def test_any_unsupported_value_raises_and_writes_nothing(self, bad: Any, where: str) -> None:
        out = io.StringIO()
        emitter = starter_emitter.TraceEmitter(out)
        emitter.emit("t", "init", {"n": 0})
        before = out.getvalue()
        with self.assertRaises(ValueError):
            if where == "state":
                emitter.emit("t", "start", {"v": bad})
            else:
                emitter.emit("t", "start", {}, {"v": bad})
        self.assertEqual(out.getvalue(), before)
        emitter.emit("t", "start", {"n": 1})
        self.assertEqual(json.loads(out.getvalue().splitlines()[-1])["seq"], 2)


SHA40 = st.text(alphabet="0123456789abcdefABCDEF", min_size=40, max_size=40)
CI_GATE_RESULT = st.fixed_dictionaries({
    "ok": st.sampled_from([True, False, 1, None]),
    "head_sha": st.one_of(SHA40, st.sampled_from([None, "", "abc"])),
    "checks": st.fixed_dictionaries({"passed": st.lists(NAME, max_size=3), "failed": st.lists(NAME, max_size=2),
                                     "pending": st.lists(NAME, max_size=2)}),
    "head_rollup_state": st.sampled_from([None, "SUCCESS", "FAILURE", "ERROR", "PENDING", "EXPECTED"]),
    "approval_gates": st.lists(NAME, max_size=2),
    "review_automation_running": st.booleans(),
    "contexts_truncated": st.booleans(),
})
POLICY = st.sampled_from(["auto", "always", "never"])
RIGOR = st.sampled_from(["standard", "high"])
TARGET_MODE = st.sampled_from(["pr", "local"])
NON_TRUE = st.sampled_from([False, None, 1, 0, "true", "yes", [], {}])
MECHANICAL_CHECKS_PASS = {"status": "pass", **{k: True for k in ("ran", "ok", "harness_valid", "doctor_ok", "hooks_ok", "read_only_probes_ok",
                                                         "formal_specs_in_sync")}}


def _mechanical_verify_receipt(**over: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "target_mode": "pr", "repo": "acme/sample", "head_sha": "c" * 40, "pr_number": 3, "harness_present": True,
        "mechanical_checks": MECHANICAL_CHECKS_PASS, "formal_spec": {"status": "skipped"},
        "ci_gate": formal.evaluate_ci_pre_gate(policy="auto", rigor="standard", target_mode="pr"),
        "gate_loosening": {"checked": True, "loosened": False, "findings": []},
    }
    kwargs.update(over)
    return formal.build_mechanical_verify_evidence(**kwargs)


class TestMechanicalVerifyProperties(unittest.TestCase):
    @BOUNDED
    @given(policy=POLICY, rigor=RIGOR, mode=TARGET_MODE, gate=st.one_of(st.none(), CI_GATE_RESULT))
    def test_ci_pre_gate_matrix_is_total_and_fail_closed(self, policy: str, rigor: str, mode: str,
                                                         gate: Any) -> None:
        out = formal.evaluate_ci_pre_gate(policy=policy, rigor=rigor, target_mode=mode, pr_gate_result=gate)
        required = mode == "pr" and (policy == "always" or (policy == "auto" and rigor == "high"))
        self.assertEqual(out["required"], required)
        self.assertIn(out["status"], vocabulary.MECHANICAL_VERIFY_STATUSES)
        self.assertEqual(out["ok"], out["status"] in ("pass", "skipped"))
        self.assertEqual(out["status"] == "skipped", not required)
        if out["status"] == "pass":
            self.assertTrue(gate["ok"] is True and validators.is_full_sha(gate["head_sha"]))
            self.assertFalse(gate["checks"]["failed"] or gate["checks"]["pending"] or gate["contexts_truncated"])
            self.assertFalse(gate["review_automation_running"])
        if required and gate is not None and (gate["checks"]["failed"] or gate["contexts_truncated"]):
            self.assertEqual(out["status"], "fail")

    @BOUNDED
    @given(rollup=st.sampled_from(["FAILURE", "ERROR", "PENDING"]), approvals=st.lists(NAME, min_size=1, max_size=3),
           sha=SHA40)
    def test_tier4_approval_gates_alone_never_block_ci(self, rollup: str, approvals: list[str], sha: str) -> None:
        gate = {"ok": True, "head_sha": sha, "checks": {"passed": ["ci"], "failed": [], "pending": []},
                "head_rollup_state": rollup, "approval_gates": approvals}
        out = formal.evaluate_ci_pre_gate(policy="always", rigor="standard", target_mode="pr", pr_gate_result=gate,
                                          expected_head_sha=sha.lower())
        self.assertEqual((out["status"], out["ok"]), ("pass", True))

    @BOUNDED
    @given(policy=st.text(max_size=8), rigor=RIGOR, mode=TARGET_MODE)
    def test_unknown_ci_policy_raises(self, policy: str, rigor: str, mode: str) -> None:
        if policy in vocabulary.GATE_VERIFY_ON_CI_POLICIES:
            return
        with self.assertRaises(ValueError):
            formal.evaluate_ci_pre_gate(policy=policy, rigor=rigor, target_mode=mode)

    @BOUNDED
    @given(prefix=SAFE_TEXT, marker=HOLDOUT_SPELLINGS, suffix=SAFE_TEXT, n=st.integers(min_value=0, max_value=4))
    def test_receipts_never_leak_holdout_references(self, prefix: str, marker: str, suffix: str, n: int) -> None:
        text = prefix + marker + suffix
        receipt = _mechanical_verify_receipt(
            public_errors=[text],
            scenarios=[{"name": text, "path": text, "executable": True}] * n,
            gate_loosening={"checked": True, "loosened": False, "findings": [text, {text: text}]},
            changed_files=[text], pure_core_globs=[text],
            hook_results=[{"name": "h", "ok": True, "stdout": text}],
        )
        self.assertFalse(vocabulary.contains_holdout_reference(json.dumps(receipt, ensure_ascii=False)))
        self.assertEqual([s["name"] for s in receipt["scenarios"]], [f"scenario-{i:02d}" for i in range(1, n + 1)])
        self.assertEqual(receipt["status"], "fail")

    @BOUNDED
    @given(flag=st.sampled_from(sorted(formal.MECHANICAL_CHECKS_FLAGS)), value=NON_TRUE)
    def test_any_non_true_mechanical_checks_flag_fails_the_receipt(self, flag: str, value: Any) -> None:
        receipt = _mechanical_verify_receipt(mechanical_checks={**MECHANICAL_CHECKS_PASS, flag: value})
        self.assertEqual((receipt["status"], receipt["ok"]), ("fail", False))
        ok, errors = formal.validate_mechanical_verify_receipt(receipt, target_mode="pr", head_sha="c" * 40,
                                                                  pr_number=3)
        self.assertFalse(ok)
        self.assertTrue(errors)
        self.assertEqual(formal.derive_fast_path_from_receipt(receipt, rigor="standard")["diff_mode"], "full")

    @BOUNDED
    @given(flag=st.sampled_from(["scripts_ok", "repo_clean"]), value=NON_TRUE, harness=st.booleans(),
           symptoms=st.lists(st.text(alphabet="abc -", max_size=6), max_size=2))
    def test_historical_legacy_fields_fail_closed_when_not_clean(self, flag: str, value: Any, harness: bool,
                                                                 symptoms: list[str]) -> None:
        receipt = _mechanical_verify_receipt(harness_present=harness, scenarios=[])
        clean = {**receipt, "mechanical_checks": {**receipt["mechanical_checks"], "scripts_ok": True, "repo_clean": True,
                                              "scripts_run": 1}, "scenario_symptom_errors": []}
        if harness:
            self.assertTrue(formal.validate_mechanical_verify_receipt(clean, target_mode="pr", head_sha="c" * 40,
                                                                         pr_number=3)[0])
        dirty = {**clean, "mechanical_checks": {**clean["mechanical_checks"], flag: value}}
        if symptoms:
            dirty = {**clean, "scenario_symptom_errors": symptoms}
        self.assertFalse(formal.validate_mechanical_verify_receipt(dirty, target_mode="pr", head_sha="c" * 40,
                                                                      pr_number=3)[0])
        self.assertTrue(formal.mechanical_verify_blocking_reasons(dirty)[0])
        self.assertFalse(formal.derive_fast_path_from_receipt(dirty, rigor="standard")["fast_path_enabled"])

    @BOUNDED
    @given(stem=st.text(alphabet="abcdefghijklmnopqrstuvwxyz_", min_size=1, max_size=12), value=NON_TRUE,
           harness=st.booleans())
    def test_failing_extra_ok_flag_is_never_projected_away(self, stem: str, value: Any, harness: bool) -> None:
        flag = f"{stem}_ok"
        receipt = _mechanical_verify_receipt(harness_present=harness, mechanical_checks={**MECHANICAL_CHECKS_PASS, flag: value})
        self.assertEqual((receipt["status"], receipt["ok"]), ("fail", False))
        forged = {**receipt, "status": "pass", "ok": True}
        self.assertFalse(formal.validate_mechanical_verify_receipt(forged, target_mode="pr", head_sha="c" * 40,
                                                                      pr_number=3)[0])
        self.assertFalse(formal.derive_fast_path_from_receipt(forged, rigor="standard")["fast_path_enabled"])

    @BOUNDED
    @given(missing=st.sets(st.sampled_from(sorted(formal.MECHANICAL_CHECKS_FLAGS)), min_size=1))
    def test_harnessed_receipt_missing_any_canonical_flag_is_invalid(self, missing: set[str]) -> None:
        receipt = _mechanical_verify_receipt()
        mechanical_checks = {k: v for k, v in receipt["mechanical_checks"].items() if k not in missing}
        forged = {**receipt, "mechanical_checks": mechanical_checks}
        self.assertFalse(formal.validate_mechanical_verify_receipt(forged, target_mode="pr", head_sha="c" * 40,
                                                                      pr_number=3)[0])
        self.assertFalse(formal.derive_fast_path_from_receipt(forged, rigor="standard")["fast_path_enabled"])

    @BOUNDED
    @given(sha=SHA40, other=SHA40, pr=st.integers(min_value=1, max_value=10**6),
           require_ci=st.booleans(), gate=st.one_of(st.none(), CI_GATE_RESULT))
    def test_validation_is_exact_on_sha_target_and_ci(self, sha: str, other: str, pr: int, require_ci: bool,
                                                      gate: Any) -> None:
        policy = "always" if gate is not None else "never"
        ci = formal.evaluate_ci_pre_gate(policy=policy, rigor="standard", target_mode="pr", pr_gate_result=gate)
        receipt = _mechanical_verify_receipt(head_sha=sha, pr_number=pr, ci_gate=ci)
        ok, _ = formal.validate_mechanical_verify_receipt(receipt, target_mode="pr", head_sha=sha, pr_number=pr,
                                                             require_ci_pass=require_ci)
        self.assertEqual(ok, receipt["status"] == "pass" and (not require_ci or ci["status"] == "pass"))
        self.assertEqual(receipt["status"] == "pass", ci["status"] in ("pass", "skipped"))
        if other.lower() != sha.lower():
            self.assertFalse(formal.validate_mechanical_verify_receipt(
                receipt, target_mode="pr", head_sha=other, pr_number=pr)[0])
        self.assertFalse(formal.validate_mechanical_verify_receipt(
            receipt, target_mode="pr", head_sha=sha, pr_number=pr + 1)[0])

    @BOUNDED
    @given(value=st.one_of(st.text(max_size=10), st.none(), st.integers(), st.booleans()))
    def test_gate_verify_on_ci_policy_values_fail_closed(self, value: Any) -> None:
        try:
            norm = config.strict_gate_verify_on_ci(value, source="gate_verify_on_ci")
        except ValueError:
            self.assertFalse(isinstance(value, str) and value.strip().lower() in vocabulary.GATE_VERIFY_ON_CI_POLICIES)
        else:
            self.assertEqual(norm, value.strip().lower())
            self.assertIn(norm, vocabulary.GATE_VERIFY_ON_CI_POLICIES)


pr_gate = _load("repos.pr_gate")
DRIFT_POLICIES = st.sampled_from(
    ["clean", "disjoint", "lockfile_only", "overlap_rebase_required", "workflow_rebase_required",
     "generated_rebase_required", "unavailable"]
)
REBASE_POLICIES = {"overlap_rebase_required", "workflow_rebase_required", "generated_rebase_required"}
ATTR_CHECKED = st.sampled_from([True, False, None, "true", 1, "<omitted>"])
ATTR_PATH = st.binary(min_size=1, max_size=12).filter(lambda b: b"\0" not in b)
ATTR_VALUE = st.sampled_from([b"true", b"TRUE", b"True", b"set", b"unset", b"false", b"unspecified", b"SET", b"1"])
git_ops = _load("repos.git_ops")
MERGEABLE = st.sampled_from(["MERGEABLE", "CONFLICTING", "UNKNOWN", ""])
MERGE_STATES = st.sampled_from(["CLEAN", "DIRTY", "CONFLICTING", "BLOCKED", "UNSTABLE", "BEHIND", "UNKNOWN", ""])


class TestOverlapRebasePolicyProperties(unittest.TestCase):
    @BOUNDED
    @given(value=st.one_of(st.text(max_size=16), st.none(), st.integers(), st.booleans(),
                           st.sampled_from([" Strict", "CONFLICTS_ONLY ", "default", "inherit"])))
    def test_policy_values_fail_closed(self, value: Any) -> None:
        try:
            norm = config.strict_overlap_rebase_policy(value, source="overlap_rebase_policy")
        except ValueError:
            self.assertFalse(isinstance(value, str) and value.strip().lower() in vocabulary.OVERLAP_REBASE_POLICIES)
        else:
            self.assertEqual(norm, value.strip().lower())
            self.assertIn(norm, vocabulary.OVERLAP_REBASE_POLICIES)

    @BOUNDED
    @given(
        policy=st.one_of(st.sampled_from(["strict", "conflicts_only", "", "Conflicts_Only"]), st.text(max_size=8)),
        drift_policy=DRIFT_POLICIES,
        ok=st.booleans(),
        mergeable=MERGEABLE,
        state=MERGE_STATES,
        files=st.lists(REL_PATH, max_size=3),
        generated=st.lists(REL_PATH, max_size=2),
        checked=ATTR_CHECKED,
    )
    def test_waiver_truth_table(self, policy: str, drift_policy: str, ok: bool, mergeable: str, state: str,
                                files: list[str], generated: list[str], checked: Any) -> None:
        drift: dict[str, Any] = {
            "ok": ok, "policy": drift_policy, "has_overlap": bool(files), "overlapping_files": list(files),
            "rebase_required": drift_policy in REBASE_POLICIES, "generated_overlapping_files": list(generated),
        }
        if checked != "<omitted>":
            drift["generated_attr_checked"] = checked
        snapshot = json.loads(json.dumps(drift))
        out = pr_gate.evaluate_overlap_rebase_drift(
            drift, overlap_rebase_policy=policy, mergeable_u=mergeable, merge_state_u=state
        )
        self.assertEqual(drift, snapshot)
        waive = (policy == "conflicts_only" and ok and drift_policy == "overlap_rebase_required"
                 and mergeable == "MERGEABLE" and state not in {"DIRTY", "CONFLICTING"}
                 and not generated and (checked is True or checked == "<omitted>"))
        self.assertIs(out["overlap_waived"], waive)
        self.assertEqual(out["overlap_rebase_policy"], "conflicts_only" if policy == "conflicts_only" else "strict")
        self.assertEqual((out["overlapping_files"], out["has_overlap"]), (snapshot["overlapping_files"],
                                                                          snapshot["has_overlap"]))
        if waive:
            self.assertEqual((out["policy"], out["rebase_required"]), ("overlap_allowed", False))
            self.assertTrue(out["waiver_reason"])
            self.assertFalse(any(t in out["waiver_reason"].lower() for t in vocabulary.GATE_LOOSENING_TOKENS))
        else:
            self.assertEqual((out["policy"], out["rebase_required"]), (drift_policy, snapshot["rebase_required"]))
            self.assertIsNone(out["waiver_reason"])
        if drift_policy in {"workflow_rebase_required", "generated_rebase_required"} or generated:
            self.assertEqual(out["rebase_required"], snapshot["rebase_required"])
            self.assertFalse(out["overlap_waived"])

    @BOUNDED
    @given(rows=st.lists(st.tuples(ATTR_PATH, ATTR_VALUE), max_size=6))
    def test_check_attr_parser_classifies_exactly_true_and_set(self, rows: list[tuple[bytes, bytes]]) -> None:
        stdout = b"".join(p + b"\0linguist-generated\0" + v + b"\0" for p, v in rows)
        expected = {p for p, v in rows if v.lower() == b"true" or v == b"set"}
        self.assertEqual(git_ops.parse_check_attr_z(stdout), expected)
        for cut in range(1, len(stdout)):
            if stdout[:cut].count(b"\0") % 3 or not stdout[:cut].endswith(b"\0"):
                self.assertIsNone(git_ops.parse_check_attr_z(stdout[:cut]))

    @BOUNDED
    @given(rows=st.lists(st.tuples(ATTR_PATH, ATTR_VALUE), min_size=1, max_size=4), attr=st.binary(max_size=20))
    def test_check_attr_parser_rejects_foreign_attributes(self, rows: list[tuple[bytes, bytes]], attr: bytes) -> None:
        if attr == b"linguist-generated" or b"\0" in attr:
            return
        stdout = b"".join(p + b"\0" + attr + b"\0" + v + b"\0" for p, v in rows)
        self.assertIsNone(git_ops.parse_check_attr_z(stdout))


generated = _load("repos.generated")
ARGV_ELEMENT = st.one_of(st.text(max_size=6), st.sampled_from(["-x", " bun ", "a\nb", "\x00", "\x7f", "\x85", " "]))
INDEX_PATH = st.binary(min_size=1, max_size=10).filter(lambda b: b"\0" not in b and b"\t" not in b)
INDEX_ENTRY = st.tuples(st.sampled_from([b"100644", b"100755", b"120000"]),
                        st.text(alphabet="0123456789abcdef", min_size=40, max_size=40).map(str.encode),
                        st.sampled_from([b"0", b"1", b"2", b"3"]))


def _clean_argv(value: Any) -> bool:
    return (isinstance(value, list) and bool(value)
            and all(isinstance(a, str) and a.strip() and not any(c in a for c in "\0\n\r\t\x7f\x85") for a in value)
            and value[0] == value[0].strip() and not value[0].startswith("-"))


class TestGeneratedRebuildProperties(unittest.TestCase):
    @BOUNDED
    @given(value=st.one_of(st.lists(ARGV_ELEMENT, max_size=4), ARGV_ELEMENT, st.none(), st.booleans(), st.integers(),
                           st.lists(st.one_of(st.none(), st.integers(), st.booleans(), ARGV_ELEMENT), max_size=3)))
    def test_rebuild_command_validation_is_fail_closed(self, value: Any) -> None:
        try:
            argv = config.strict_generated_rebuild_command(value, source="generated_rebuild_command")
        except ValueError:
            self.assertFalse(_clean_argv(value) and all(not any(ord(c) < 32 or 127 <= ord(c) < 160 for c in a)
                                                        for a in value))
        else:
            self.assertTrue(_clean_argv(value))
            self.assertEqual(argv, list(value))
            self.assertFalse(any(ord(c) < 32 or 127 <= ord(c) < 160 for a in argv for c in a))
            self.assertEqual(config.strict_generated_rebuild_command(argv, source="x"), argv)

    @BOUNDED
    @given(before=st.sampled_from([None, "", "p1", "p2"]), after=st.sampled_from([None, "", "p1", "p2"]),
           rebuilt=st.booleans(), overlap=st.booleans(), checked=st.booleans())
    def test_restack_continuity_never_survives_generated_drift(self, before: Any, after: Any, rebuilt: bool,
                                                               overlap: bool, checked: bool) -> None:
        continuous = generated.restack_continuity(before, after, generated_rebuilt=rebuilt,
                                                  generated_overlap=overlap, overlap_checked=checked)
        if rebuilt or overlap or not checked:
            self.assertFalse(continuous)
        else:
            self.assertIs(continuous, bool(before) and before == after)

    @BOUNDED
    @given(entries=st.dictionaries(INDEX_PATH, INDEX_ENTRY, max_size=5))
    def test_ls_files_stage_parser_round_trips_and_fails_closed(self, entries: dict[bytes, Any]) -> None:
        stdout = b"".join(b"%s %s %s\t%s\0" % (m, o, s, p) for p, (m, o, s) in entries.items())
        stage0 = {p: (m, o) for p, (m, o, s) in entries.items() if s == b"0"}
        unmerged = {p for p, (_, _, s) in entries.items() if s != b"0"}
        self.assertEqual(generated.parse_ls_files_stage_z(stdout), (stage0, unmerged))
        for cut in range(1, len(stdout)):
            if not stdout[:cut].endswith(b"\0"):
                self.assertIsNone(generated.parse_ls_files_stage_z(stdout[:cut]))
        self.assertIsNone(generated.parse_ls_files_stage_z(stdout.decode("latin-1")))

    @BOUNDED
    @given(entries=st.dictionaries(INDEX_PATH, INDEX_ENTRY, min_size=1, max_size=5), data=st.data())
    def test_index_guard_flags_exactly_changes_outside_the_allowed_paths(self, entries: dict[bytes, Any],
                                                                         data: Any) -> None:
        before = {p: (m, o) for p, (m, o, _) in entries.items()}
        target = data.draw(st.sampled_from(sorted(before)))
        allowed = data.draw(st.sets(st.sampled_from(sorted(before))))
        changed = {**before, target: (b"100644", b"f" * 40 if before[target][1] != b"f" * 40 else b"e" * 40)}
        dropped = {p: e for p, e in before.items() if p != target}
        self.assertTrue(generated.index_unchanged_outside(before, before, allowed))
        self.assertIs(generated.index_unchanged_outside(before, changed, allowed), target in allowed)
        self.assertIs(generated.index_unchanged_outside(before, dropped, allowed), target in allowed)
        self.assertIs(generated.index_unchanged_outside(dropped, before, allowed), target in allowed)
        self.assertEqual(generated.index_delta(before, before), set())
        self.assertEqual(generated.index_delta(before, changed), {target})
        self.assertEqual(generated.index_delta(before, dropped), {target})
        self.assertEqual(generated.index_delta(dropped, before), {target})

    @BOUNDED
    @given(tags=st.dictionaries(INDEX_PATH, st.sampled_from([b"H", b"h", b"S", b"s", b"M", b"R"]), max_size=5))
    def test_ls_files_v_parser_round_trips_and_flags_new_visibility_tags(self, tags: dict[bytes, bytes]) -> None:
        stdout = b"".join(b"%s %s\0" % (t, p) for p, t in tags.items())
        self.assertEqual(generated.parse_ls_files_v_z(stdout), tags)
        for cut in range(1, len(stdout)):
            if not stdout[:cut].endswith(b"\0"):
                self.assertIsNone(generated.parse_ls_files_v_z(stdout[:cut]))
        self.assertIsNone(generated.parse_ls_files_v_z(stdout.decode("latin-1")))
        normal = {p: b"H" for p in tags}
        self.assertEqual(generated.flags_changed(normal, tags), {p for p, t in tags.items() if t != b"H"})
        self.assertEqual(generated.flags_changed(tags, tags), set())
        self.assertEqual(generated.flags_changed(tags, normal), set())


UNIT_SLUG = st.from_regex(r"\A[a-z0-9](?:[a-z0-9-]{0,10}[a-z0-9])?\Z", fullmatch=True).filter(
    lambda s: not vocabulary.contains_holdout_reference(s))
PHASE_SPELLINGS = st.sampled_from(sorted({*vocabulary.CARD_PHASE_ALIASES, *vocabulary.CARD_PHASES}))
RETRY_CARD = st.fixed_dictionaries({
    "unit": st.one_of(st.none(), st.sampled_from(["u1", "u2"])),
    "phase": st.sampled_from(["build", "implement", "verify-diff", "define"]),
    "status": st.sampled_from(["done", "running", "cancelled", "archived", "blocked"]),
    "workstream": st.sampled_from(["t1", "t2"]),
    "runs": st.integers(0, 4),
    "pr": st.one_of(st.none(), st.integers(1, 3)),
})


def _retry_inputs(cards: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    tasks = [{"id": f"c{i}", "phase": c["phase"], "status": c["status"], "workstream": c["workstream"],
              "body": f"- Unit: `{c['unit']}`" if c["unit"] else "",
              "pr": {"repo": "a/b", "number": c["pr"]} if c["pr"] else None} for i, c in enumerate(cards)]
    return tasks, {f"c{i}": [{}] * c["runs"] for i, c in enumerate(cards)}


class TestGlossaryUnitRetryProperties(unittest.TestCase):
    @BOUNDED
    @given(slug=UNIT_SLUG, pad=st.sampled_from(["", " ", "  "]), upper=st.booleans())
    def test_unit_slug_round_trips_through_validator_and_stamp(self, slug: str, pad: str, upper: bool) -> None:
        raw = slug.upper() if upper else slug
        self.assertEqual(validators.validate_unit_slug(raw), slug)
        self.assertEqual(validators.validate_unit_slug(validators.validate_unit_slug(raw)), slug)
        self.assertEqual(verification.parse_unit_slug(f"# Card\n- Unit: `{raw}`\nbody"), slug)
        if pad:
            with self.assertRaises(ValueError):
                validators.validate_unit_slug(pad + raw + pad)

    @BOUNDED
    @given(text=st.text(max_size=20))
    def test_unit_slug_never_coerces_invalid_text(self, text: str) -> None:
        try:
            slug = validators.validate_unit_slug(text)
        except ValueError:
            return
        self.assertRegex(slug, validators.UNIT_SLUG_RE)
        self.assertFalse(vocabulary.contains_holdout_reference(slug))
        self.assertEqual(slug, text.lower())

    @BOUNDED
    @given(phase=PHASE_SPELLINGS)
    def test_card_phase_aliases_are_idempotent(self, phase: str) -> None:
        canon = vocabulary.normalize_card_phase(phase)
        self.assertIn(canon, vocabulary.CARD_PHASES)
        self.assertEqual(vocabulary.normalize_card_phase(canon), canon)
        self.assertEqual(vocabulary.normalize_card_phase(phase.upper()), canon)

    @BOUNDED
    @given(phase=st.sampled_from([*vocabulary.TRAIL_PHASES, "build", "verify-code", "verify-behavior"]))
    def test_trail_filter_values_match_both_spellings(self, phase: str) -> None:
        values = vocabulary.trail_phase_filter_values(phase)
        self.assertIn(phase, values)
        for value in values:
            self.assertEqual(set(vocabulary.trail_phase_filter_values(value)), set(values))

    @BOUNDED
    @given(cards=st.lists(RETRY_CARD, max_size=8), limit=st.one_of(st.none(), st.integers(-1, 4), st.booleans()))
    def test_unit_retries_are_consistent_and_budgeted(self, cards: list[dict[str, Any]], limit: Any) -> None:
        tasks, runs = _retry_inputs(cards)
        out = verification.summarize_unit_retries(tasks, runs, max_retries=limit)
        valid = limit if type(limit) is int and limit >= 1 else None
        self.assertEqual(out["max_retries"], valid)
        for entry in out["by_unit"].values():
            self.assertEqual(entry["retries"], max(0, entry["executions"] - 1))
            self.assertGreaterEqual(entry["executions"], entry["card_count"])
            self.assertGreaterEqual(entry["executions"], entry["run_count"])
            allowed, _ = verification.check_unit_retry_budget(entry, limit)
            self.assertEqual(allowed, valid is not None and entry["executions"] <= valid)
            if valid is not None:
                self.assertEqual(entry["budget_exhausted"], entry["retries_remaining"] == 0)
        self.assertEqual(out["total_retries"], sum(e["retries"] for e in out["by_unit"].values()))

    @BOUNDED
    @given(cards=st.lists(RETRY_CARD, max_size=8), merged=st.lists(st.integers(1, 3), max_size=3),
           kind=st.sampled_from([None, "feature", "investigate"]), report=st.booleans())
    def test_workstream_closure_is_fail_closed(self, cards: list[dict[str, Any]], merged: list[int], kind: Any,
                                                report: bool) -> None:
        tasks, _ = _retry_inputs(cards)
        res = verification.evaluate_workstream_closure(kind, tasks, [{"repo": "A/B", "number": n} for n in merged],
                                                       report_exists=report)
        self.assertEqual(res["closed"], res["reason"] is not None)
        if res["closed"]:
            self.assertEqual(res["active_cards"], 0)
            self.assertEqual(res["merged_units"], res["units_total"])
        self.assertLessEqual(res["merged_units"], res["units_total"])
        self.assertEqual(verification.evaluate_workstream_closure(kind, tasks, [], report_exists=report)["closed"],
                         res["closed"] and kind == "investigate")

    @BOUNDED
    @given(cards=st.lists(RETRY_CARD, max_size=8), merged=st.lists(st.integers(1, 3), max_size=3),
           kind=st.sampled_from([None, "feature", "quick", "investigate"]), report=st.booleans(),
           planned=st.one_of(st.none(), st.integers(-1, 4), st.booleans()), quick=st.booleans(),
           done_at=st.one_of(st.none(), st.floats(allow_nan=True, allow_infinity=True)),
           created=st.lists(st.one_of(st.none(), st.floats(0, 400)), min_size=8, max_size=8))
    def test_one_closure_rule_never_infers_done(self, cards: list[dict[str, Any]], merged: list[int], kind: Any,
                                                report: bool, planned: Any, quick: bool, done_at: Any,
                                                created: list[Any]) -> None:
        tasks = [{**t, "created_at": created[i]} for i, t in enumerate(_retry_inputs(cards)[0])]
        prs = [{"repo": "A/B", "number": n} for n in merged]
        marks = {"quick": quick, "marked_done_at": done_at}
        res = closure.workstream_closure(kind, tasks, prs, planned_units=planned, marks=marks, report_exists=report)
        base = verification.evaluate_workstream_closure(kind, tasks, prs, report_exists=report)
        self.assertEqual(res, closure.workstream_closure(kind, tasks, prs, planned_units=planned, marks=marks,
                                                         report_exists=report))
        self.assertEqual(res["closed"], res["reason"] is not None)
        if res["closed"]:
            self.assertEqual(res["active_cards"], 0)  # never done with a live card
            self.assertIsNone(res["waiting_reason"])
        if kind == "investigate":
            self.assertEqual((res["closed"], res["reason"]), (base["closed"], base["reason"]))
        elif closure.planned_unit_count(planned, quick or kind == "quick") is None and done_at is None:
            self.assertFalse(res["closed"])  # an unknown planned count and no Done row never reads done
        self.assertEqual(res["waiting_reason"] == "between_units",
                         kind != "investigate" and base["closed"] and not res["closed"])

    @BOUNDED
    @given(cards=st.lists(RETRY_CARD, max_size=8), merged=st.lists(st.integers(1, 3), max_size=3),
           kind=st.sampled_from([None, "feature", "quick", "investigate"]), report=st.booleans(),
           planned=st.one_of(st.none(), st.integers(0, 3)), held=st.booleans(),
           units=st.lists(st.sampled_from(["merged", "closed", "open", "unknown"]), max_size=3))
    def test_manual_done_succeeds_only_when_the_closure_rule_then_closes(
            self, cards: list[dict[str, Any]], merged: list[int], kind: Any, report: bool, planned: Any, held: bool,
            units: list[str]) -> None:
        tasks = [{**t, "created_at": 100.0} for t in _retry_inputs(cards)[0]]
        marks = {"marked_done_at": 200.0, "marked_done_id": "d_1", "card_ids": ["c0", "c1"]} if held else None
        inputs = {"mode": kind, "cards": tasks, "merged_prs": [{"repo": "a/b", "number": n} for n in merged],
                  "planned_units": planned, "marks": marks, "report_exists": report}
        started = [{"key": f"u{i}", "state": state} for i, state in enumerate(units)]
        res = closure.manual_done_decision(inputs, started, 300.0)
        self.assertIn(res["action"], ("refuse", "already_done", "write"))
        if res["action"] == "refuse":
            self.assertTrue(res["error"])
            return
        self.assertIsNone(closure.manual_done_refusal(tasks, started))
        row = {"marked_done_at": 300.0, "marked_done_id": "d_2", "card_ids": res["card_ids"]}
        after = {**inputs, "marks": row} if res["action"] == "write" else inputs
        self.assertIs(closure.workstream_closure(**after)["closed"], True)  # every success is served done
        again = closure.manual_done_decision(after, started, 301.0)
        self.assertEqual(again["action"], "already_done")  # idempotent: a repeat never writes a second row


def _load_formal_tool() -> types.ModuleType:
    if "_formal_trace_check_props" not in sys.modules:
        spec = importlib.util.spec_from_file_location("_formal_trace_check_props", ROOT / "tools" /
                                                      "formal_trace_check.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules["_formal_trace_check_props"] = module
        spec.loader.exec_module(module)
    return sys.modules["_formal_trace_check_props"]


close_archive = _load("repos.close_archive")
CARD_STATUSES = st.sampled_from(["todo", "ready", "running", "blocked", "done", "review", "triage", "archived"])
ARCHIVE_TASK = st.fixed_dictionaries({
    "id": st.sampled_from([f"t_{i}" for i in range(8)]),
    "status": CARD_STATUSES,
    "workstream": st.sampled_from(["ws-a", "ws-b"]),
    "assignee": st.sampled_from(["factonio", "other"]),
})
PR_CARD = st.tuples(ARCHIVE_TASK, st.integers(20, 22)).map(lambda tn: (
    {**tn[0], "title": "[implement] x", "skills": json.dumps(["factonio:implement"]), "body": "", "result": ""},
    [{"metadata": json.dumps({"repo": "acme/x", "pr_number": tn[1]})}],
))


findings_ledger = _load("verification.findings_ledger")
_SYMPTOM_TEXT = st.one_of(st.none(), st.integers(), st.text(alphabet="abc /:#\n", max_size=12))
_SECRET_VALUE = st.one_of(st.text(alphabet="XYZ", min_size=1, max_size=6), st.lists(st.just("XYZ"), max_size=2),
                          st.dictionaries(st.just("k"), st.just("XYZ"), max_size=1))


class TestFindingsLedgerBarrierProperties(unittest.TestCase):
    @BOUNDED
    @given(symptoms=st.dictionaries(st.sampled_from(["rule", "kind", "input", "observed", "expected"]), _SYMPTOM_TEXT),
           extra=st.dictionaries(st.text(alphabet="abcdefgh_", min_size=1, max_size=8).filter(
               lambda k: k not in ("rule", "kind", "input", "observed", "expected")), _SECRET_VALUE, max_size=4),
           as_string=st.booleans())
    def test_no_field_outside_the_symptoms_reaches_a_behavior_entry(self, symptoms: dict[str, Any],
                                                                     extra: dict[str, Any], as_string: bool) -> None:
        item: Any = json.dumps({**extra, **symptoms}) if as_string else {**extra, **symptoms}
        task = {"id": "t_b", "status": "done", "created_at": 1, "skills": '["factonio:verify-behavior"]',
                "body": "## Card\n- Unit: `u1`\n\n## Unit\nx\n"}
        meta = json.dumps({"verdict": "reject", "findings": [item]})
        ledger = findings_ledger.build_findings_ledger([task], {"t_b": [{"metadata": meta}]}, [], unit="u1")
        (entry,) = ledger["entries"]
        self.assertLessEqual(set(entry["details"]), {"input", "observed", "expected", "finding"})
        self.assertNotIn("XYZ", json.dumps(entry))
        self.assertNotIn("XYZ", findings_ledger.render_entry(entry))


class TestCloseArchiveProperties(unittest.TestCase):
    @BOUNDED
    @given(tasks=st.lists(ARCHIVE_TASK, max_size=10))
    def test_workstream_plan_refuses_any_running_card_and_never_rearchives(self, tasks: list[dict[str, Any]]) -> None:
        plan = close_archive.plan_workstream_archive("ws-a", tasks)
        scoped = [t for t in tasks if t["workstream"] == "ws-a" and t["assignee"] == "factonio"]
        running = {t["id"] for t in scoped if t["status"] == "running"}
        self.assertEqual(set(plan["running_card_ids"]), running)
        self.assertEqual(plan["refused"], bool(running))
        self.assertEqual(plan["not_found"], not scoped)
        archivable = set(plan["archivable_card_ids"])
        self.assertTrue(archivable <= {t["id"] for t in scoped if t["status"] not in ("running", "archived")})
        self.assertEqual(archivable & running, set())
        self.assertEqual(plan["already_archived"], bool(scoped) and all(t["status"] == "archived" for t in scoped))
        self.assertEqual(plan, close_archive.plan_workstream_archive("ws-a", list(reversed(tasks))))

    @BOUNDED
    @given(cards=st.lists(PR_CARD, max_size=8), ws=st.booleans(), workstream=st.sampled_from([None, "ws-a"]))
    def test_pr_scope_never_touches_running_or_foreign_cards(self, cards: list[Any], ws: bool, workstream: Any) -> None:
        plan = close_archive.plan_pr_close_scope("ACME/X", 21, cards, workstream=workstream, archive_workstream=ws)
        self.assertEqual(set(plan["archivable_card_ids"]) & set(plan["running_card_ids"]), set())
        if plan["refused"]:
            self.assertTrue(plan["error"])
            return
        self.assertEqual(plan["running_card_ids"], [])
        for card_id in plan["archivable_card_ids"]:
            live = [(t, runs) for t, runs in cards if t["id"] == card_id and t["assignee"] == "factonio"
                    and t["status"] not in ("archived", "running")]
            if not ws:
                live = [(t, runs) for t, runs in live if json.loads(runs[0]["metadata"])["pr_number"] == 21]
            if plan["workstream"]:
                live = [(t, runs) for t, runs in live if t["workstream"] == plan["workstream"]]
            self.assertTrue(live, card_id)

    @BOUNDED
    @given(reason=st.sampled_from(["superseded", "abandoned", "merged", ""]),
           sup=st.one_of(st.none(), st.integers(-2, 23), st.booleans(), st.floats(allow_nan=True)),
           pr=st.one_of(st.integers(-1, 22), st.booleans()))
    def test_close_inputs_accept_exactly_the_valid_combinations(self, reason: str, sup: Any, pr: Any) -> None:
        valid_pr = type(pr) is int and pr >= 1
        valid_sup = sup is None or (reason == "superseded" and type(sup) is int and sup >= 1 and sup != pr)
        valid = valid_pr and reason in ("superseded", "abandoned") and valid_sup
        kwargs = dict(reason=reason, superseded_by_pr=sup, delete_branch=False, archive_workstream=False,
                      workstream=None, card_id=None, why=None, actor="cli")
        if valid:
            got = close_archive._validate_close_pr_inputs("acme/x", pr, **kwargs)
            self.assertEqual((got["pr_number"], got["reason"], got["superseded_by_pr"]), (pr, reason, sup))
        else:
            with self.assertRaises(ValueError):
                close_archive._validate_close_pr_inputs("acme/x", pr, **kwargs)


worktrees = _load("repos.worktrees")
_PROP_CHECKOUT, _PROP_WS = "/nonexistent-factonio-prop/repo", "/nonexistent-factonio-prop/ws"
WT_SEGMENT = st.sampled_from(["t_0a", "t_ff1", "T_AB", "t_xyz", "t_", "..", ".", "manual", "review", "t_0a.b"])
BRANCH_PREFIX = st.text(alphabet="abAB09._-/", min_size=0, max_size=6)
BRANCH_KIND = st.sampled_from(["t_0a", "t_f", "T_0A", "t_x", "retry-", "stack-", "main", ""])
BRANCH_TAIL = st.text(alphabet="ab01-_./ ", max_size=6)


class TestWorktreeHousekeepingProperties(unittest.TestCase):
    @BOUNDED
    @given(segments=st.lists(WT_SEGMENT, max_size=4), workspaces=st.booleans())
    def test_owned_label_is_exactly_lexical_t_hex_containment_and_path_free(self, segments: list[str],
                                                                             workspaces: bool) -> None:
        root, prefix = (_PROP_WS, "kanban-workspaces") if workspaces else (f"{_PROP_CHECKOUT}/.worktrees", ".worktrees")
        label = worktrees.owned_worktree_label("/".join([root, *segments]), _PROP_CHECKOUT, [_PROP_WS])
        parts = [s for s in segments if s != "."]
        owned = ".." not in parts and bool(parts) and re.fullmatch(r"t_[0-9a-f]+", parts[0]) is not None
        self.assertEqual(label, "/".join([prefix, *parts]) if owned else None)
        self.assertNotIn("nonexistent", label or "")
        self.assertIsNone(worktrees.owned_worktree_label("/".join([_PROP_CHECKOUT, "manual", *segments]),
                                                         _PROP_CHECKOUT, [_PROP_WS]))

    @BOUNDED
    @given(prefix=BRANCH_PREFIX, kind=BRANCH_KIND, tail=BRANCH_TAIL)
    def test_worker_branch_needs_one_prefix_segment_and_a_worker_kind(self, prefix: str, kind: str, tail: str) -> None:
        name = f"{prefix}/{kind}{tail}"
        accepted = worktrees.is_factonio_worker_branch(name)
        if accepted:
            head, rest = name.split("/", 1)
            self.assertRegex(head, r"\A[A-Za-z0-9][A-Za-z0-9._-]*\Z")
            self.assertRegex(rest, r"\A(t_[0-9a-f]+|retry-|stack-)")
            self.assertNotIn(" ", name)
        self.assertFalse(worktrees.is_factonio_worker_branch(f"x/{name}"))  # two prefix segments
        self.assertFalse(worktrees.is_factonio_worker_branch(f"{kind}{tail}"))
        for base in ("main", "master", "trunk", "develop"):
            self.assertFalse(worktrees.is_factonio_worker_branch(base))


UNIT_SLUG = st.from_regex(r"[a-z0-9]{1,6}(-[a-z0-9]{1,6}){0,2}", fullmatch=True)
IGNORED_DIR = st.one_of(st.sampled_from(["__pycache__", "node_modules"]), NAME.map(lambda n: "." + n))
UNIT_ENTRY = st.sampled_from([None, "dir", "file", "bad"])


class TestUnitScopedScenarioProperties(unittest.TestCase):
    """`harness.schema.resolve_unit_scenario_scope`: the `holdout/<unit-slug>/` decision table."""

    schema = _load("harness.schema")

    @BOUNDED
    @given(dirs=st.lists(NAME, max_size=5), kind=UNIT_ENTRY, bad=st.integers(0, 3))
    def test_unscoped_runs_everything_regardless_of_layout(self, dirs: list[str], kind: Any, bad: int) -> None:
        self.assertEqual(self.schema.resolve_unit_scenario_scope(None, dirs, unit_entry_kind=kind, top_bad_count=bad),
                         {"unit": None, "mode": "all", "subdir": None, "errors": []})

    @BOUNDED
    @given(unit=UNIT_SLUG, dirs=st.lists(st.one_of(NAME, IGNORED_DIR), max_size=6), kind=UNIT_ENTRY,
           bad=st.integers(0, 3))
    def test_decision_table_is_total_and_fails_closed(self, unit: str, dirs: list[str], kind: Any, bad: int) -> None:
        res = self.schema.resolve_unit_scenario_scope(unit, dirs, unit_entry_kind=kind, top_bad_count=bad)
        partitioned = any(not self.schema.is_ignored_scenario_dir(d) for d in dirs)
        if bad or kind == "bad":
            expected = ("bad", None)
        elif kind == "dir":
            expected = ("unit", unit)
        else:
            expected = ("missing" if partitioned else "flat", None)
        self.assertEqual((res["mode"], res["subdir"], res["unit"]), (*expected, unit))
        self.assertEqual(bool(res["errors"]), res["mode"] in ("bad", "missing"))
        for err in res["errors"]:
            self.assertFalse(vocabulary.contains_holdout_reference(err), err)
            self.assertEqual(vocabulary.scrub_public(err), err)
            for d in dirs:
                if d != unit and len(d) > 2:
                    self.assertNotIn(d, err)

    @BOUNDED
    @given(dirs=st.lists(IGNORED_DIR, max_size=5), unit=UNIT_SLUG)
    def test_hidden_and_cache_dirs_never_partition(self, dirs: list[str], unit: str) -> None:
        self.assertEqual(self.schema.resolve_unit_scenario_scope(unit, dirs)["mode"], "flat")
        self.assertTrue(all(self.schema.is_ignored_scenario_dir(d) for d in dirs))

    @BOUNDED
    @given(bad=st.one_of(st.sampled_from(["../x", "a/b", "", " ", "x\x00", "Holdout", "a_b", ".hidden"]),
                         st.integers(), st.booleans()))
    def test_invalid_unit_slugs_raise(self, bad: Any) -> None:
        with self.assertRaises(ValueError):
            self.schema.resolve_unit_scenario_scope(bad, ["a"])


ANY_TEXT = st.one_of(SAFE_TEXT, HOLDOUT_SPELLINGS, st.text(max_size=80), LINE_BREAKING_TEXT)
FIELD_VALUE = st.one_of(ANY_TEXT, st.integers(), st.floats(), st.booleans(), st.none(), st.lists(ANY_TEXT, max_size=3))


class TestSummariesCoreProperties(unittest.TestCase):
    sc = summaries_core

    @BOUNDED
    @given(kind=st.sampled_from(summaries_core.SUMMARY_KINDS),
           fields=st.dictionaries(st.one_of(SAFE_TEXT, HOLDOUT_SPELLINGS), FIELD_VALUE, max_size=6))
    def test_prepared_input_is_scrubbed_finite_and_order_independent(self, kind: str, fields: dict[str, Any]) -> None:
        prepared = self.sc.prepare_summary_input(kind, fields)
        self.assertFalse(any(vocabulary.contains_holdout_reference(s) for s in _strings(prepared["fields"])))
        json.dumps(prepared, allow_nan=False)
        reordered = self.sc.prepare_summary_input(kind, dict(reversed(list(fields.items()))))
        self.assertEqual(self.sc.compute_input_digest(prepared), self.sc.compute_input_digest(reordered))
        self.assertEqual(self.sc.prepare_summary_input(kind, prepared["fields"]), prepared)

    @BOUNDED
    @given(name=ANY_TEXT)
    def test_parsed_names_are_clean_bounded_single_lines(self, name: str) -> None:
        got = self.sc.parse_name_output(json.dumps({"name": name}))
        if got is not None:
            self.assertLessEqual(len(got), self.sc.MAX_NAME_CHARS)
            self.assertEqual(got, got.strip())
            self.assertFalse(vocabulary.contains_holdout_reference(got))
            self.assertTrue(got.isprintable())
            self.assertEqual(self.sc.sanitize_served_entry("card_name", {"name": got}), got)

    @BOUNDED
    @given(headline=ANY_TEXT, detail=ANY_TEXT, raw=st.text(max_size=60))
    def test_parsed_attention_obeys_the_output_contract(self, headline: str, detail: str, raw: str) -> None:
        self.assertIn(self.sc.parse_attention_output(raw), (None, self.sc.parse_attention_output(raw.strip())))
        got = self.sc.parse_attention_output(json.dumps({"headline": headline, "detail": detail}))
        if got is None:
            return
        self.assertLessEqual(len(got["headline"]), self.sc.MAX_HEADLINE_CHARS)
        self.assertLessEqual(len(got["detail"]), self.sc.MAX_DETAIL_CHARS)
        for text in got.values():
            self.assertFalse(vocabulary.contains_holdout_reference(text))
            self.assertTrue(text.isprintable())
        self.assertEqual(self.sc.sanitize_served_entry("watchdog_alert", got), got)

    @BOUNDED
    @given(prefix=SAFE_TEXT, pad=st.integers(min_value=0, max_value=3 * summaries_core.MAX_INPUT_FIELD_CHARS),
           ref=HOLDOUT_SPELLINGS, at=st.integers(min_value=0, max_value=summaries_core.MAX_INPUT_LIST_ITEMS + 10))
    def test_restricted_reference_anywhere_redacts_the_whole_field(self, prefix: str, pad: int, ref: str,
                                                                    at: int) -> None:
        items = ["ok"] * (summaries_core.MAX_INPUT_LIST_ITEMS + 11)
        items[at] = prefix + ref
        prepared = self.sc.prepare_summary_input("card_name", {"body": prefix + "x" * pad + ref, "list": items})
        redacted = vocabulary.HOLDOUT_REDACTED
        expected = ["ok"] * summaries_core.MAX_INPUT_LIST_ITEMS
        if at < summaries_core.MAX_INPUT_LIST_ITEMS:
            expected[at] = redacted
        self.assertEqual(prepared["fields"], {"body": redacted, "list": expected})

    @BOUNDED
    @given(key=st.one_of(SAFE_TEXT, HOLDOUT_SPELLINGS), value=st.one_of(SAFE_TEXT, HOLDOUT_SPELLINGS),
           nested=st.booleans())
    def test_parsers_reject_restricted_references_in_any_key_or_value(self, key: str, value: str,
                                                                      nested: bool) -> None:
        extra: Any = {key: {"n": [value]}} if nested else {key: value}
        dirty = vocabulary.contains_holdout_reference(key) or vocabulary.contains_holdout_reference(value)
        name = self.sc.parse_name_output(json.dumps({"name": "Accepted label", "z": extra}))
        attn = self.sc.parse_attention_output(json.dumps({"headline": "H", "detail": "D.", "z": extra}))
        self.assertEqual(name is None, dirty)
        self.assertEqual(attn is None, dirty)
        self.assertEqual(self.sc.sanitize_served_entry("card_name", {"name": "Accepted label", "z": extra}) is None,
                         dirty)

    @BOUNDED
    @given(attempts=st.integers(min_value=1, max_value=50))
    def test_retry_policy_is_bounded_and_monotone(self, attempts: int) -> None:
        delay = self.sc.retry_backoff_seconds(attempts)
        self.assertLessEqual(self.sc.retry_backoff_seconds(attempts - 1 or 1), delay)
        self.assertLessEqual(delay, self.sc.RETRY_MAX_SECONDS)
        self.assertEqual(self.sc.status_after_failure(attempts) == "failed", attempts >= self.sc.MAX_SUMMARY_ATTEMPTS)


ARGV_ITEM = st.text(min_size=1, max_size=12).filter(lambda s: s.strip() and "\x00" not in s)
BAD_ARGV_ITEM = st.one_of(st.just(""), st.text(alphabet=" \t\n\r", min_size=1, max_size=4),
                          st.text(max_size=6).map(lambda s: s + "\x00"), st.text(max_size=6).map(lambda s: s + "\ud800"),
                          st.integers(), st.none(), st.booleans())


class TestSetupCommandProperties(unittest.TestCase):
    """`harness.schema` opt-in Mechanical Verification `setup_command` / `setup_timeout` validation and the `setup` receipt."""

    schema = _load("harness.schema")

    @BOUNDED
    @given(argv=st.lists(ARGV_ITEM, min_size=1, max_size=5))
    def test_valid_argv_is_preserved_verbatim(self, argv: list[str]) -> None:
        self.assertEqual(self.schema.validate_setup_command(argv), argv)
        self.assertEqual(self.schema.setup_command_errors({"setup_command": argv}), [])

    @BOUNDED
    @given(argv=st.lists(ARGV_ITEM, max_size=4), bad=BAD_ARGV_ITEM, pos=st.integers(0, 4))
    def test_any_bad_element_fails_closed(self, argv: list[Any], bad: Any, pos: int) -> None:
        argv.insert(min(pos, len(argv)), bad)
        with self.assertRaises(ValueError):
            self.schema.validate_setup_command(argv)
        self.assertEqual(len(self.schema.setup_command_errors({"setup_command": argv})), 1)

    @BOUNDED
    @given(value=st.one_of(st.integers(), st.floats(allow_nan=True, allow_infinity=True), st.booleans(), st.none(),
                           st.text(max_size=5)))
    def test_timeout_accepted_iff_finite_in_range(self, value: Any) -> None:
        ok = (not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)
              and 0 < value <= self.schema.MAX_SETUP_TIMEOUT)
        self.assertEqual(not self.schema.setup_command_errors({"setup_timeout": value}), ok)

    @BOUNDED
    @given(raw=st.one_of(st.none(), st.dictionaries(st.sampled_from(["ran", "status", "ok", "exit_code", "timed_out",
                                                                     "duration_s", "stderr"]),
                                                    FIELD_VALUE, max_size=7)))
    def test_receipt_is_fixed_key_and_fails_closed(self, raw: Any) -> None:
        out = self.schema.normalize_setup_receipt(raw)
        self.assertEqual(sorted(out), ["dep_cache", "duration_s", "exit_code", "ok", "ran", "status", "timed_out"])
        self.assertIn(out["status"], self.schema.SETUP_STATUSES)
        self.assertEqual(out["ok"], out["status"] != "fail")
        self.assertTrue(isinstance(out["duration_s"], float) and math.isfinite(out["duration_s"])
                        and out["duration_s"] >= 0)
        self.assertEqual(out["status"] == "skipped", not out["ran"])
        if out["status"] == "pass":
            self.assertTrue(raw["ok"] is True and raw["exit_code"] == 0 and raw["timed_out"] is False)

    @BOUNDED
    @given(duration=st.one_of(st.integers(), st.integers(min_value=2**1020, max_value=10**400),
                              st.floats(allow_nan=True, allow_infinity=True)))
    def test_receipt_duration_is_a_finite_float_for_any_number(self, duration: Any) -> None:
        raw = {"ran": True, "status": "pass", "ok": True, "exit_code": 0, "timed_out": False, "duration_s": duration}
        out = self.schema.normalize_setup_receipt(raw)["duration_s"]
        self.assertTrue(isinstance(out, float) and math.isfinite(out) and out >= 0)


TIMING_VALUE = st.one_of(st.floats(allow_nan=True, allow_infinity=True), st.integers(min_value=-10, max_value=10**6),
                         st.booleans(), st.none(), st.text(max_size=3))
LIVE_HOOK = st.fixed_dictionaries({"name": st.sampled_from(["arch", "props", "model", "lint"]),
                                   "kind": st.sampled_from(["architecture", "property_test", "formal_spec"]),
                                   "optional": st.booleans(), "timeout_s": st.integers(min_value=1, max_value=4000)})


class TestMechanicalVerifyTimingProperties(unittest.TestCase):
    @BOUNDED
    @given(value=TIMING_VALUE)
    def test_duration_normalization_is_finite_non_negative_and_idempotent(self, value: Any) -> None:
        out = vocabulary.duration_or_none(value)
        if out is not None:
            self.assertIsInstance(out, float)
            self.assertTrue(math.isfinite(out) and out >= 0)
            self.assertEqual(vocabulary.duration_or_none(out), out)
        timeout = vocabulary.timeout_or_none(value)
        self.assertTrue(timeout is None or (type(timeout) is int and timeout > 0))

    @BOUNDED
    @given(overall=TIMING_VALUE, local=TIMING_VALUE, hook_d=TIMING_VALUE, hook_t=TIMING_VALUE)
    def test_receipt_timings_are_well_typed_and_never_change_the_status(self, overall: Any, local: Any,
                                                                       hook_d: Any, hook_t: Any) -> None:
        hooks = [{"name": "arch", "kind": "architecture", "ok": True, "duration_s": hook_d, "timeout_s": hook_t},
                 {"name": "props", "kind": "property_test", "ok": True}]
        plain = _mechanical_verify_receipt(hook_results=[{k: v for k, v in h.items() if k in ("name", "kind", "ok")}
                                                for h in hooks])
        timed = _mechanical_verify_receipt(duration_s=overall, hook_results=hooks,
                                  mechanical_checks={**MECHANICAL_CHECKS_PASS, "duration_s": local})
        self.assertEqual((timed["status"], timed["ok"]), (plain["status"], plain["ok"]))
        self.assertEqual(formal._timing_errors(timed), [])
        for holder in (timed, timed["mechanical_checks"], *timed["hook_results"]):
            if "duration_s" in holder:
                self.assertIsNotNone(vocabulary.duration_or_none(holder["duration_s"]))
        json.dumps(timed, allow_nan=False)

    @BOUNDED
    @given(timeouts=st.lists(st.integers(min_value=0, max_value=5000), max_size=4))
    def test_stale_window_is_bounded_and_covers_the_active_timeout(self, timeouts: list[int]) -> None:
        hooks = [{"name": f"h{i}", "status": "running", "timeout_s": t} for i, t in enumerate(timeouts)]
        window = live_progress.max_stale_s({"active_timeout_s": None, "hooks": hooks})
        self.assertTrue(180 <= window <= 1800)
        self.assertGreaterEqual(window, min(1800, max(timeouts, default=0) + 60))

    @BOUNDED
    @given(hooks=st.lists(LIVE_HOOK, max_size=6), finished=st.lists(st.tuples(st.integers(0, 5), st.booleans()),
                                                                      max_size=8))
    def test_progress_events_always_yield_a_normalized_snapshot(self, hooks: list[dict[str, Any]],
                                                                finished: list[tuple[int, bool]]) -> None:
        now = "2026-12-01T12:00:00.000000Z"
        snap = live_progress.new_live_snapshot(
            workstream="t1", repo="acme-sample", repo_slug="acme-sample", target_mode="pr", pr_number=7, branch=None,
            base_branch="main", head_sha="a" * 40, ci_policy="auto", ci_required=False, writer_pid=1, now_iso=now)
        snap = live_progress.apply_progress_event(snap, {"event": "hooks_planned", "hooks": hooks}, now)
        for idx, ok in finished:
            name = hooks[idx]["name"] if idx < len(hooks) else "missing"
            snap = live_progress.apply_progress_event(snap, {"event": "hook_started", "name": name}, now)
            snap = live_progress.apply_progress_event(
                snap, {"event": "hook_finished", "name": name, "ok": ok, "duration_s": 1.0}, now)
        self.assertEqual(live_progress.normalize_live_snapshot(snap), snap)
        entry = live_progress.live_gate_entry(snap)
        self.assertEqual((entry["live"], entry["status"], entry["ok"]), (True, "running", False))
        self.assertFalse(vocabulary.contains_holdout_reference(json.dumps(entry)))

    @BOUNDED
    @given(prs=st.lists(st.integers(1, 5), max_size=5, unique=True), live_prs=st.lists(st.integers(1, 7), max_size=4,
                                                                                         unique=True),
           live_newer=st.booleans())
    def test_merge_keeps_one_entry_per_target(self, prs: list[int], live_prs: list[int], live_newer: bool) -> None:
        receipts = [{"live": False, "repo_slug": "acme-x", "target_mode": "pr", "pr_number": n,
                     "ts": "2026-12-01T12:00:00.000000Z"} for n in prs]
        started = "2026-12-01T12:00:01.000000Z" if live_newer else "2026-12-01T11:59:59.000000Z"
        live = [{"live": True, "repo_slug": "acme-x", "target_mode": "pr", "pr_number": n, "started_at": started}
                for n in live_prs]
        merged = live_progress.merge_live_gates(receipts, live)
        keys = [g["pr_number"] for g in merged]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(set(keys), set(prs) | set(live_prs))
        for g in merged:
            expect_live = g["pr_number"] not in prs or live_newer
            self.assertEqual(g["live"], g["pr_number"] in live_prs and expect_live)


WT_PATH = st.builds(lambda a, b: f"/tmp/{a}/factonio-mechanical-verify-wt-{b}", SEGMENT, SEGMENT)
EXCERPT_TEXT = st.one_of(SAFE_TEXT, st.text(max_size=300), HOLDOUT_SPELLINGS,
                         st.builds(lambda a, h, b: f"{a}{h}{b}", st.text(max_size=250), HOLDOUT_SPELLINGS,
                                   st.text(max_size=20)))


class TestMechanicalVerifyPublicDiagnosticsProperties(unittest.TestCase):
    """`harness.schema` temp-path scrubbing and excerpt-only barrier redaction of Mechanical Verification public errors."""

    schema = _load("harness.schema")

    def _assert_public(self, out: str) -> None:
        self.assertTrue(vocabulary.is_utf8_text(out), repr(out))
        self.assertFalse(vocabulary.contains_holdout_reference(out), repr(out))
        self.assertNotIn("factonio-mechanical-verify-wt-", out)

    @BOUNDED
    @given(paths=st.lists(WT_PATH, min_size=1, max_size=4), parts=st.lists(SAFE_TEXT, min_size=1, max_size=4))
    def test_scrub_removes_every_worktree_path(self, paths: list[str], parts: list[str]) -> None:
        nested = [*paths, *(f"{p}/wt" for p in paths)]
        text = "".join(f"{part}{nested[i % len(nested)]}" for i, part in enumerate(parts))
        out = self.schema.scrub_worktree_paths(text, nested)
        self.assertNotIn("factonio-mechanical-verify-wt-", out)
        self.assertEqual(self.schema.scrub_worktree_paths(out, nested), out)

    @BOUNDED
    @given(text=SAFE_TEXT)
    def test_scrub_without_paths_is_identity(self, text: str) -> None:
        self.assertEqual(self.schema.scrub_worktree_paths(text, []), text)
        self.assertEqual(self.schema.scrub_worktree_paths(text, [""]), text)

    @BOUNDED
    @given(text=EXCERPT_TEXT, paths=st.lists(WT_PATH, max_size=3), limit=st.integers(min_value=0, max_value=250))
    def test_excerpt_is_barrier_safe_and_bounded(self, text: str, paths: list[str], limit: int) -> None:
        out = self.schema.sanitize_public_excerpt(f"{text}{''.join(paths)}", worktree_paths=paths, limit=limit)
        self._assert_public(out)
        self.assertTrue(out == "[redacted]" or len(out) <= limit, (out, limit))

    @BOUNDED
    @given(prefix=st.text(alphabet="abc ", max_size=250), token=HOLDOUT_SPELLINGS,
           limit=st.integers(min_value=1, max_value=260))
    def test_truncation_never_hides_a_barrier_token(self, prefix: str, token: str, limit: int) -> None:
        self.assertEqual(self.schema.sanitize_public_excerpt(prefix + token, limit=limit), "[redacted]")

    @BOUNDED
    @given(code=st.integers(min_value=-255, max_value=255), timed_out=st.booleans(),
           timeout=st.one_of(st.integers(min_value=1, max_value=1800),
                             st.floats(min_value=0.5, max_value=1800, allow_nan=False)),
           line=EXCERPT_TEXT, paths=st.lists(WT_PATH, max_size=2))
    def test_setup_failure_error_keeps_its_diagnostic(self, code: int, timed_out: bool, timeout: float, line: str,
                                                      paths: list[str]) -> None:
        out = self.schema.format_setup_failure_error(exit_code=code, timed_out=timed_out, timeout=timeout,
                                                     first_output_line=line + "".join(paths), worktree_paths=paths)
        why = f"timed out after {timeout:g}s" if timed_out else f"exited with code {code}"
        self.assertTrue(out.startswith(f"setup_command {why}; Mechanical Verification failed fast before Doctor, hooks and read-only probes"))
        self._assert_public(out)
        self.assertEqual(" (first output line: " in out, bool((line + "".join(paths)).strip()))

    @BOUNDED
    @given(paths=st.lists(st.one_of(REL_PATH, st.text(max_size=12), HOLDOUT_SPELLINGS), max_size=9),
           max_items=st.integers(min_value=0, max_value=7))
    def test_mutation_paths_are_sanitized_one_by_one(self, paths: list[str], max_items: int) -> None:
        out = self.schema.sanitize_mutation_paths(paths, max_items=max_items)
        self._assert_public(out)
        unique = sorted(set(paths))
        more = len(unique) - max_items
        self.assertEqual(out.endswith(f" (+{more} more)"), more > 0)
        safe = [p for p in unique[:max_items] if p.isprintable() and vocabulary.is_utf8_text(p)
                and not vocabulary.contains_holdout_reference(p) and p == vocabulary.redact_holdout_text(p)
                and len(p) <= 200 and ", " not in p]
        for path in safe:
            self.assertIn(path, out)


HOST_LABEL = st.from_regex(r"[a-z0-9](?:[a-z0-9-]{0,10}[a-z0-9])?", fullmatch=True)
OWNER_NAME = st.from_regex(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,10}", fullmatch=True).filter(
    lambda s: s not in (".", "..") and not s.endswith(".git"))


class TestForgeIdentityProperties(unittest.TestCase):
    """`validate_github_host` / `parse_repo_spec` / local names: idempotent, fail closed, host-preserving."""

    @BOUNDED
    @given(labels=st.lists(HOST_LABEL, min_size=2, max_size=5))
    def test_valid_hosts_are_fixed_points(self, labels: list[str]) -> None:
        host = ".".join(labels)
        if vocabulary.contains_holdout_reference(host):
            return
        self.assertEqual(validators.validate_github_host(host), host)

    @BOUNDED
    @given(text=st.text(max_size=40))
    def test_any_accepted_host_is_a_lowercase_fqdn(self, text: str) -> None:
        try:
            host = validators.validate_github_host(text)
        except ValueError:
            return
        self.assertEqual(host, text)
        self.assertTrue(host.isascii() and host == host.lower() and "." in host and len(host) <= 253)
        self.assertFalse(any(c in host for c in "/:@ \t\n") or ".." in host)

    @BOUNDED
    @given(labels=st.lists(HOST_LABEL, min_size=2, max_size=4), owner=OWNER_NAME, name=OWNER_NAME,
           form=st.sampled_from(["https://{h}/{o}/{n}", "http://{h}/{o}/{n}/", "git@{h}:{o}/{n}.git",
                                 "ssh://git@{h}/{o}/{n}"]))
    def test_url_forms_round_trip_owner_repo_and_host(self, labels: list[str], owner: str, name: str,
                                                       form: str) -> None:
        host = ".".join(labels)
        if vocabulary.contains_holdout_reference(host):
            return
        full, slug, got = validators.parse_repo_spec(form.format(h=host, o=owner, n=name))
        self.assertEqual(full, f"{owner}/{name}")
        self.assertEqual(got, None if host == "github.com" else host)
        self.assertEqual(validators.parse_repo_spec(full, host=host), (full, slug, got))
        other = "x" + host
        with self.assertRaises(ValueError):
            validators.parse_repo_spec(form.format(h=host, o=owner, n=name), host=other)

    @BOUNDED
    @given(spec=st.text(max_size=40), host=st.one_of(st.none(), st.text(max_size=20)))
    def test_parse_repo_spec_never_returns_github_com_or_an_invalid_host(self, spec: str, host: Any) -> None:
        try:
            full, _slug, got = validators.parse_repo_spec(spec, host=host)
        except ValueError:
            return
        self.assertRegex(full, validators.OWNER_REPO_RE)
        self.assertNotEqual(got, "github.com")
        if got is not None:
            self.assertEqual(validators.validate_github_host(got), got)

    @BOUNDED
    @given(text=st.text(max_size=30))
    def test_derived_local_names_are_local_and_idempotent(self, text: str) -> None:
        try:
            full, slug = validators.derive_local_repo_name(text)
        except ValueError:
            return
        self.assertTrue(validators.is_local_repo_name(full))
        self.assertEqual(validators.derive_local_repo_name(full.split("/", 1)[1]), (full, slug))
        self.assertEqual(validators.normalize_repo(full), (full, slug))


CI_LINE = st.one_of(
    st.sampled_from(["- run: |", "  - run: >-", "run: pytest -q", "    make test", "", "  # c", "      set -e",
                     "  script:", "  before_script:", "    - npm test", "    - |", "      cargo test \\", "x: ${{ y }}"]),
    st.text(alphabet="abc -|>:#\\\"'\t", max_size=16))
DIR_NAME = st.one_of(SEGMENT, st.text(alphabet="ab .-_'$*\\\n\x00/", min_size=1, max_size=8),
                     st.sampled_from(["tests", "node_modules", ".git", "-rf", "my app", "it's"]))
POLY_MANIFEST = st.sampled_from(["uv.lock", "pyproject.toml", "package.json", "pnpm-lock.yaml", "go.mod", "Cargo.toml",
                                 "pom.xml", "App.csproj", "Gemfile", "composer.json", "mix.exs", "CMakeLists.txt",
                                 "README.md"])


LABEL = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=1, max_size=12)
HOST = st.lists(LABEL, min_size=2, max_size=4).map(".".join).filter(lambda h: "holdout" not in h)
PATH_SEGMENT = st.text(alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_", min_size=1, max_size=10)
REPO_PATH = st.lists(PATH_SEGMENT, min_size=2, max_size=5).map("/".join).filter(
    lambda p: "holdout" not in p.lower() and any(c.isalnum() for c in p))


class TestForgePortProperties(unittest.TestCase):
    @BOUNDED
    @given(host=HOST, port=st.integers(-5, 70000))
    def test_forge_host_port_range_is_exactly_1_to_65535(self, host: str, port: int) -> None:
        self.assertEqual(validators.validate_forge_host(host), host)
        value = f"{host}:{port}"
        if 1 <= port <= 65535:
            self.assertEqual(validators.validate_forge_host(value), value)
        else:
            with self.assertRaises(ValueError):
                validators.validate_forge_host(value)
        with self.assertRaises(ValueError):
            validators.validate_forge_host(value.upper() if value != value.upper() else f"https://{value}")

    @BOUNDED
    @given(path=REPO_PATH, host=HOST, port=st.one_of(st.none(), st.integers(1, 65535)), form=st.sampled_from(
        ["https", "http", "ssh", "scp", "bare"]), git=st.booleans())
    def test_forge_spec_round_trips_every_url_form(self, path: str, host: str, port: Any, form: str, git: bool) -> None:
        netloc = host if port is None or form == "scp" else f"{host}:{port}"
        suffix = ".git" if git else ""
        spec = {"https": f"https://{netloc}/{path}{suffix}", "http": f"http://{netloc}/{path}{suffix}",
                "ssh": f"ssh://git@{netloc}/{path}{suffix}", "scp": f"git@{host}:{path}{suffix}",
                "bare": f"{path}{suffix}"}[form]
        parsed, slug, resolved = validators.parse_forge_repo_spec(spec, default_host="gitlab.com")
        self.assertEqual(parsed, path)
        self.assertEqual(resolved, None if form == "bare" or netloc == "gitlab.com" else netloc)
        self.assertRegex(slug, r"\A[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\Z")
        self.assertLessEqual(len(slug), 64)
        self.assertEqual(validators.parse_forge_repo_spec(spec, default_host=netloc)[2], None)
        if path.count("/") == 1:
            self.assertEqual(slug, validators.normalize_repo(path)[1])

    @BOUNDED
    @given(segments=st.lists(st.sampled_from(["a", "B9", "_x", ".", "..", "-a", "", "a b", "é"]), min_size=1,
                             max_size=4))
    def test_repo_path_accepts_only_safe_multi_segment_paths(self, segments: list[str]) -> None:
        path = "/".join(segments)
        safe = len(segments) >= 2 and all(s in ("a", "B9", "_x") for s in segments)
        if safe:
            self.assertEqual(validators.validate_repo_path(path), path)
        else:
            with self.assertRaises(ValueError):
                validators.validate_repo_path(path)

    @BOUNDED
    @given(value=st.one_of(st.integers(-3, 10**12), st.booleans(), st.floats(), st.text(max_size=12), st.none()),
           forge=st.sampled_from(["github", "gitlab"]))
    def test_numbered_change_ids_are_strict_positive_ints(self, value: Any, forge: str) -> None:
        canonical = (type(value) is int and 1 <= value <= 9_999_999_999) or (
            isinstance(value, str) and value.isascii() and value.isdigit() and value[0] != "0" and len(value) <= 10)
        if canonical:
            self.assertEqual(validators.validate_change_id(value, forge=forge), int(value))
        else:
            with self.assertRaises(ValueError):
                validators.validate_change_id(value, forge=forge)

    @BOUNDED
    @given(ids=st.lists(st.sampled_from(["github", "gitlab", "local", "x-1", "Bad", "", "a_b"]), max_size=8))
    def test_registry_keeps_first_registration_and_rejects_duplicates(self, ids: list[str]) -> None:
        reg: Any = registries.Registry("forge")
        accepted: list[str] = []
        for n, item_id in enumerate(ids):
            valid = registries.ADAPTER_ID_RE.fullmatch(item_id) is not None and item_id not in accepted
            if valid:
                self.assertEqual(reg.register(item_id, n), n)
                accepted.append(item_id)
            else:
                with self.assertRaises(ValueError):
                    reg.register(item_id, n)
        self.assertEqual(reg.ids(), tuple(accepted))
        for item_id in accepted:
            self.assertEqual(reg.register_once(item_id, -1), reg.get(item_id))

    @BOUNDED
    @given(forge=st.one_of(st.none(), st.sampled_from(["github", "gitlab", "local", "GitHub", ""])),
           local_only=st.booleans(), owner=st.sampled_from(["acme", "local", "LOCAL"]))
    def test_resolve_repo_forge_id_is_explicit_or_legacy(self, forge: Any, local_only: bool, owner: str) -> None:
        entry = {"repo": f"{owner}/svc", "local_only": local_only, **({} if forge is None else {"forge": forge})}
        if forge is None:
            legacy = "local" if local_only or owner.lower() == "local" else "github"
            self.assertEqual(registries.resolve_repo_forge_id(entry), legacy)
        elif forge in vocabulary.FORGE_IDS:
            self.assertEqual(registries.resolve_repo_forge_id(entry), forge)
        else:
            with self.assertRaises(ValueError):
                registries.resolve_repo_forge_id(entry)


class TestPolyglotProperties(unittest.TestCase):
    @BOUNDED
    @given(lines=st.lists(CI_LINE, max_size=30))
    def test_ci_parsers_are_bounded_unique_and_clean(self, lines: list[str]) -> None:
        text = "\n".join(lines)
        for parse in (harness_profiles.extract_workflow_run_commands, harness_profiles.extract_gitlab_ci_commands):
            out = parse(text)
            self.assertEqual(len(out), len(set(out)))
            for cmd in out:
                self.assertTrue(cmd and cmd == cmd.strip() and "\n" not in cmd and "${{" not in cmd)
                self.assertFalse(cmd.startswith("#"))
            self.assertEqual(parse(text + "\n#" * harness_profiles.MAX_CI_LINES), [])
        recipes = harness_profiles.extract_justfile_targets(text)
        self.assertEqual(len(recipes), len(set(recipes)))
        self.assertFalse(any(r.startswith("_") or r in ("alias", "set", "export") for r in recipes))

    @BOUNDED
    @given(words=st.lists(NAME, min_size=1, max_size=4),
           style=st.sampled_from(["plain", "wrapped", "single", "double", "literal", "folded"]))
    def test_every_yaml_scalar_style_keeps_the_whole_command(self, words: list[str], style: str) -> None:
        cmd = " ".join(["make", *words])
        pad = "\n" + " " * 10
        rendered = {"plain": cmd, "wrapped": pad.join(cmd.split(" ")), "single": f"'{cmd}'", "double": f'"{cmd}"',
                    "literal": "|" + pad + cmd, "folded": ">-" + pad + pad.join(cmd.split(" "))}[style]
        gha = f"jobs:\n  t:\n    steps:\n      - run: {rendered}\n"
        gitlab = f"t:\n  script:\n    - {rendered}\n"
        self.assertEqual(harness_profiles.extract_workflow_run_commands(gha), [cmd])
        self.assertEqual(harness_profiles.extract_gitlab_ci_commands(gitlab), [cmd])

    @BOUNDED
    @given(before=st.lists(NAME, min_size=1, max_size=4), script=st.lists(NAME, min_size=1, max_size=4))
    def test_gitlab_before_and_after_script_never_leak(self, before: list[str], script: list[str]) -> None:
        hidden = [f"pip install setup-{b}" for b in before]
        text = ("before_script:\n" + "".join(f"  - {h}\n" for h in hidden) + "job:\n  script:\n"
                + "".join(f"    - make run-{s}\n" for s in script) + "  after_script:\n"
                + "".join(f"    - {h}\n" for h in hidden))
        self.assertEqual(harness_profiles.extract_gitlab_ci_commands(text), list(dict.fromkeys(f"make run-{s}" for s in script)))

    @BOUNDED
    @given(layout=st.dictionaries(DIR_NAME, st.lists(POLY_MANIFEST, min_size=1, max_size=3), max_size=6),
           root=st.lists(POLY_MANIFEST, max_size=3))
    def test_subdir_commands_are_scoped_to_safe_directories(self, layout: dict[str, list[str]],
                                                           root: list[str]) -> None:
        files = set(root) | {f"{d}/{m}" for d, ms in layout.items() for m in ms}
        out = harness_profiles.detect_subdir_polyglot(files, list(layout))
        self.assertEqual([e["dir"] for e in out], sorted(e["dir"] for e in out))
        self.assertLessEqual(len(out), harness_profiles.MAX_POLYGLOT_DIRS)
        for entry in out:
            directory = entry["dir"]
            self.assertEqual(harness_profiles._safe_subdir(directory), directory)
            self.assertFalse(any(ord(c) < 32 for c in directory) or directory.startswith(("-", ".")))
            prefix = f"cd {harness_profiles.posix_quote(directory)} && "
            for cmds in entry["commands"].values():
                self.assertTrue(all(c.startswith(prefix) for c in cmds))
            self.assertTrue(entry["stack_profiles"])
        profiles = harness_profiles.detect_stack_profiles([], files)
        order = [p.id for p in harness_profiles.STACK_PROFILES]
        self.assertEqual(profiles, sorted(profiles, key=order.index))

    @BOUNDED
    @given(word=st.text(alphabet=st.characters(blacklist_characters="\x00"), min_size=1, max_size=20))
    def test_posix_quote_round_trips_through_a_posix_shell_lexer(self, word: str) -> None:
        import shlex

        self.assertEqual(shlex.split(f"cd {harness_profiles.posix_quote(word)}"), ["cd", word])


# A source file per scanned extension carrying a route and a CLI name every scanner reports outside hidden dirs.
HIDDEN_SOURCES = {
    "s.py": "@app.get('/py')\ndef f():\n    pass\n\nsub.add_parser('pycli')\n",
    "s.ts": "app.post('/ts', h)\n", "route.ts": "export {}\n", "main.go": 'http.HandleFunc("/go", h)\nUse: "gocli"\n',
    "lib.rs": '#[get("/rs")]\n#[command(name = "rscli")]\n', "r.rb": "get '/rb'\n", "A.java": '@GetMapping("/j")\n',
    "h.c": "int x;\n", "m.php": "<?php\n",
}
HIDDEN_DIR = st.text(alphabet="abcdefxyz", min_size=1, max_size=4).map(lambda s: "." + s)
HIDDEN_PATH = st.tuples(st.lists(SEGMENT, max_size=2), HIDDEN_DIR, st.lists(SEGMENT, max_size=2),
                        st.sampled_from(sorted(HIDDEN_SOURCES))).map(lambda t: "/".join([*t[0], t[1], *t[2], t[3]]))


class TestHiddenScanPathProperties(unittest.TestCase):
    @BOUNDED
    @given(dirs=st.lists(st.one_of(SEGMENT, HIDDEN_DIR), max_size=4), name=st.sampled_from(sorted(HIDDEN_SOURCES)))
    def test_hidden_means_a_dot_directory_component(self, dirs: list[str], name: str) -> None:
        rel = "/".join([*dirs, "." + name])
        self.assertEqual(harness_detect.is_hidden_scan_path(rel), any(d.startswith(".") for d in dirs))

    @BOUNDED
    @given(paths=st.lists(HIDDEN_PATH, min_size=1, max_size=6, unique=True), go_mod=st.booleans())
    def test_hidden_dir_files_never_yield_stacks_or_surfaces(self, paths: list[str], go_mod: bool) -> None:
        root = Path(tempfile.mkdtemp(prefix="factonio-hidden-"))
        try:
            for rel in paths:
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text(HIDDEN_SOURCES[rel.rsplit("/", 1)[-1]], encoding="utf-8")
            if go_mod:
                (root / "go.mod").write_text("module example.com/x\n", encoding="utf-8")
            routes: dict[str, str] = {}
            cli: dict[str, str] = {}
            langs: list[str] = []
            sources = harness_detect.profile_scan_sources(root, sorted(paths), routes, cli, langs.append)
            self.assertEqual((routes, cli, langs), ({}, {}, []))
            self.assertEqual(sources, sorted(paths))
            profile = harness_detect.detect_repo_profile(root)
            self.assertEqual(profile["stack"], ["go"] if go_mod else [])
            self.assertEqual((profile["secondary_stacks"], profile["routes"], profile["cli_commands"]), ([], [], []))
        finally:
            shutil.rmtree(root, ignore_errors=True)


JSON_VALUES = st.recursive(
    st.none() | st.booleans() | st.integers() | st.text(alphabet='ab/*,"\\ \n{}[]', max_size=8),
    lambda inner: st.lists(inner, max_size=3) | st.dictionaries(st.text(alphabet="ab/*,", max_size=4), inner, max_size=3),
    max_leaves=8,
)
TOOL_NAME = st.text(alphabet="abcXYZ019_./:-", min_size=0, max_size=10).map(lambda s: "a" + s)


class TestEnvRunnerProperties(unittest.TestCase):
    @BOUNDED
    @given(value=JSON_VALUES, indent=st.sampled_from([None, 1]))
    def test_strip_jsonc_is_the_identity_on_json_and_drops_comments_and_trailing_commas(self, value: Any,
                                                                                    indent: Any) -> None:
        text = json.dumps(value, indent=indent)
        self.assertEqual(json.loads(runner_common.strip_jsonc(text)), value)
        wrapped = f'// lead\n{{"v": /* c, ] */ {text}, // tail\n "w": [{text},],}}'
        self.assertEqual(json.loads(runner_common.strip_jsonc(wrapped)), {"v": value, "w": [value]})

    @BOUNDED
    @given(rel=REL_PATH, bad=st.sampled_from(["..", ".", "", ".git", ".factonio"]), pos=st.integers(0, 3))
    def test_runner_paths_are_normalized_relative_and_container_paths_absolute(self, rel: str, bad: str,
                                                                               pos: int) -> None:
        self.assertEqual(validators.validate_runner_rel_path(rel), rel)
        self.assertEqual(validators.validate_container_abs_path("/" + rel), "/" + rel)
        segments = rel.split("/")
        segments.insert(min(pos, len(segments)), bad)
        for value in ("/".join(segments), "/" + rel, rel + "/"):
            with self.assertRaises(ValueError):
                validators.validate_runner_rel_path(value)
        container_bad = [rel, "/" + rel + "/"] + ([] if bad in validators.PROTECTED_REPO_DIRS else ["/" + "/".join(segments)])
        for value in container_bad:
            with self.assertRaises(ValueError):
                validators.validate_container_abs_path(value)

    @BOUNDED
    @given(tools=st.lists(st.tuples(TOOL_NAME, NAME.filter(lambda s: s[0].isalnum() and "holdout" not in s.lower())),
                          min_size=1, max_size=16, unique=True),
           config=st.none() | REL_PATH.map(lambda p: p + ".toml"), junk=st.sampled_from([" ", ";", "$", "`", "\n"]))
    def test_mise_runtime_round_trips_and_rejects_shell_characters(self, tools: list[tuple[str, str]],
                                                                   config: Any, junk: str) -> None:
        specs = [f"{name}@{version}" for name, version in tools]
        raw: dict[str, Any] = {"runner": "mise", "tools": specs, **({} if config is None else {"config_file": config})}
        self.assertEqual(registries.validate_runtime_config(raw).to_dict(), raw)
        for i, spec in enumerate(specs):
            with self.assertRaises(ValueError):
                registries.validate_runtime_config({**raw, "tools": [*specs[:i], spec + junk, *specs[i + 1:]]})

    @BOUNDED
    @given(runtime=st.one_of(
        st.just({"runner": "host"}),
        st.fixed_dictionaries({"runner": st.just("mise")}, optional={
            "config_file": REL_PATH.map(lambda p: p + ".toml"),
            "tools": st.lists(TOOL_NAME.map(lambda n: n + "@1"), min_size=1, max_size=3, unique=True)}),
        st.fixed_dictionaries({"runner": st.just("devcontainer")}, optional={
            "config_path": REL_PATH.map(lambda p: p + ".json"), "workspace_folder": REL_PATH.map(lambda p: "/" + p)})),
        junk=JSON_VALUES)
    def test_runtime_is_canonical_and_only_an_identical_runtime_avoids_loosening(self, runtime: dict[str, Any],
                                                                               junk: Any) -> None:
        loosening = _load("harness.loosening")
        self.assertEqual(harness_schema.validate_runtime(runtime), runtime)
        self.assertEqual(loosening.canonical_runtime({"schema_version": 3, "runtime": runtime}), runtime)
        self.assertEqual(loosening.canonical_runtime({"schema_version": 2}), {"runner": "host"})
        live = loosening.canonical_runtime({"schema_version": 3, "runtime": junk})
        self.assertEqual(live == runtime, junk == runtime)
        if not isinstance(live, dict):
            self.assertEqual(live, ("invalid", json.dumps(junk, sort_keys=True, default=repr)))


SARIF_RESULT = st.fixed_dictionaries({}, optional={
    "level": st.sampled_from(["error", "warning", "note", "none"]),
    "kind": st.sampled_from(["fail", "pass", "review", "open"]),
    "suppressions": st.lists(st.fixed_dictionaries({}, optional={
        "status": st.sampled_from(["accepted", "underReview", "rejected"])}), max_size=2),
    "ruleIndex": st.sampled_from([-1, 0, 1]),
    "message": st.fixed_dictionaries({"text": ANY_TEXT}),
})
SARIF_RULES = [{"id": "A", "defaultConfiguration": {"level": "error"}}, {"id": "B"}]
MUTANT_STATUS = st.sampled_from(["Killed", "Survived", "Timeout", "NoCoverage", "CompileError", "RuntimeError",
                                 "Ignored", "Pending"])
CRAP = st.floats(min_value=0, max_value=1e6, allow_nan=False, allow_infinity=False)
JUNIT_CHILDREN = st.lists(st.sampled_from(["error", "failure", "skipped", "system-out"]), max_size=3)
JUNIT_FRAGMENTS = st.lists(st.sampled_from([
    "<testsuites>", "</testsuites>", "<testsuite>", "</testsuite>", "<testcase name='a'>", "</testcase>",
    "<testcase line='0'/>", "<failure/>", "<error message='&amp;'/>", "&e;", "<!DOCTYPE t>",
    '<!ENTITY e "x">', '<?xml version="1.0" encoding="utf-16"?>', "\x00", "\udcff", "<testcase/>",
]), max_size=12).map(lambda parts: "".join(parts).encode("utf-8", "surrogateescape"))
LCOV_FRAGMENTS = st.lists(st.sampled_from([
    "TN:t\n", "SF:a.py\n", "SF:\n", "DA:1,1\n", "DA:0,1\n", "DA:2,-1\n", "DA:3,0,ck\n", "LF:9\n", "end_of_record\n",
    "\n", "junk\n", "\x00", "\udcff", "\r\n", "da:1,1\n",
]), max_size=12).map(lambda parts: "".join(parts).encode("utf-8", "surrogateescape"))
LINE_SET = st.sets(st.integers(1, 50), max_size=12)
# {path: ({line: hits}, ...records)}: every record of a file lists a hit count per instrumented line.
LCOV_FILES = st.dictionaries(st.sampled_from(["a.py", "src/b.c", "C:\\x\\c.ts", "d e.go"]),
                             st.lists(st.dictionaries(st.integers(1, 40), st.integers(0, 3), max_size=8),
                                      min_size=1, max_size=3), min_size=1, max_size=4)
COVERAGE_PY_FILES = st.dictionaries(st.text(min_size=1, max_size=6).filter(lambda p: p.strip() and "\0" not in p),
                                    st.tuples(LINE_SET, LINE_SET), min_size=1, max_size=4)
COVERAGE_PY_FUZZ = st.fixed_dictionaries({"meta": st.fixed_dictionaries({"format": st.sampled_from([2, 3, 4, True])}),
                                          "files": st.dictionaries(st.sampled_from(["a", "", "b\0"]), st.fixed_dictionaries({
                                              "executed_lines": st.lists(st.integers(-1, 3) | st.booleans(), max_size=3),
                                              "missing_lines": st.lists(st.integers(-1, 3), max_size=3)}), max_size=2)})

# Spans as (trace index, duration ns, error, attribute keys, parent pick: -1 root, else an earlier span of the trace).
OTEL_FOREST = st.lists(st.tuples(st.integers(0, 2), st.integers(0, 10**12), st.booleans(),
                                 st.frozensets(st.sampled_from(["a", "b", "service.name"]), max_size=3),
                                 st.integers(-1, 30)), max_size=25)


def _report_parser(parser_id: str) -> Any:
    return registries.REPORT_PARSER_REGISTRY.get(parser_id)


class TestReportParserProperties(unittest.TestCase):
    @BOUNDED
    @given(runs=st.lists(st.lists(SARIF_RESULT, max_size=30), max_size=3))
    def test_sarif_buckets_partition_every_result(self, runs: list[list[dict[str, Any]]]) -> None:
        doc = {"version": "2.1.0", "runs": [{"tool": {"driver": {"rules": SARIF_RULES}}, "results": r} for r in runs]}
        summary = _report_parser("sarif").parse(json.dumps(doc).encode())
        m = summary.metrics
        buckets = ("error_count", "warning_count", "note_count", "none_count", "suppressed_count")
        self.assertEqual(m["total_count"], sum(m[b] for b in buckets))
        self.assertEqual(m["total_count"], sum(len(r) for r in runs))
        self.assertEqual(summary.finding_count, m["error_count"] + m["warning_count"] + m["note_count"])
        self.assertEqual(len(summary.findings), min(summary.finding_count, ports.MAX_REPORT_FINDINGS))
        for finding in summary.findings:
            self.assertNotIn("\n", finding.message)
            self.assertFalse(vocabulary.contains_holdout_reference(finding.message))

    @BOUNDED
    @given(files=st.dictionaries(REL_PATH, st.lists(MUTANT_STATUS, max_size=30), max_size=3),
           claimed=st.floats(allow_nan=False, allow_infinity=False))
    def test_mutation_score_is_bounded_or_null_and_ignores_the_claimed_score(self, files: dict[str, list[str]],
                                                                            claimed: float) -> None:
        doc = {"schemaVersion": "2", "mutationScore": claimed,
               "files": {p: {"mutants": [{"status": s} for s in statuses]} for p, statuses in files.items()}}
        summary = _report_parser("mutation_v2").parse(json.dumps(doc).encode())
        m, statuses = summary.metrics, [s for ss in files.values() for s in ss]
        self.assertEqual(m["mutant_count"], len(statuses))
        valid = sum(statuses.count(s) for s in ("Killed", "Timeout", "Survived", "NoCoverage"))
        if valid == 0:
            self.assertIsNone(m["mutation_score"])
        else:
            self.assertTrue(0.0 <= m["mutation_score"] <= 100.0)
        self.assertEqual(summary.finding_count, statuses.count("Survived") + statuses.count("NoCoverage"))
        self.assertLessEqual(len(summary.findings), ports.MAX_REPORT_FINDINGS)

    @BOUNDED
    @given(craps=st.lists(st.tuples(CRAP, st.booleans()), max_size=30))
    def test_worst_crap_is_the_max_over_non_exempt_functions(self, craps: list[tuple[float, bool]]) -> None:
        entries = [({"path": "a.py", "function": f"f{i}", "line": i + 1, "crap": c}, ex)
                   for i, (c, ex) in enumerate(craps)]
        doc = {"checked": [e for e, _ in entries], "violations": [], "exempt": [e for e, ex in entries if ex],
               "errors": [], "dry": {"ran": False, "ok": True}, "ok": False}
        summary = _report_parser("code_health").parse(json.dumps(doc).encode())
        self.assertEqual(summary.metrics["worst_crap"], max((c for c, ex in craps if not ex), default=0.0))
        self.assertEqual(summary.metrics["checked_count"], len(craps))

    @BOUNDED
    @given(dry=st.one_of(st.none(), st.tuples(st.booleans(), st.booleans())))
    def test_dry_failed_is_null_only_without_a_dry_key(self, dry: Optional[tuple[bool, bool]]) -> None:
        doc: dict[str, Any] = {"checked": [], "violations": [], "exempt": [], "errors": [], "ok": True}
        if dry is not None:
            doc["dry"] = {"ran": dry[0], "ok": dry[1]}
        metric = _report_parser("code_health").parse(json.dumps(doc).encode()).metrics["dry_failed"]
        self.assertEqual(metric, None if dry is None else int(dry[0] and not dry[1]))

    @BOUNDED
    @given(suites=st.lists(st.tuples(st.integers(0, 3), st.lists(JUNIT_CHILDREN, max_size=8)), max_size=4),
           claimed=st.integers(0, 10**6))
    def test_junit_counts_round_trip_from_generated_testcases(self, suites: list[tuple[int, list[list[str]]]],
                                                             claimed: int) -> None:
        def outcome(children: list[str]) -> str:
            return next((tag for tag in ("error", "failure", "skipped") if tag in children), "passed")

        xml = "".join("<testsuite>" * (depth + 1) + "".join(
            f"<testcase classname='c' name='t{i}'>{''.join(f'<{c}/>' for c in children)}</testcase>"
            for i, children in enumerate(cases)) + "</testsuite>" * (depth + 1) for depth, cases in suites)
        doc = f"<testsuites tests='{claimed}' failures='{claimed}'>{xml}</testsuites>".encode()
        summary = _report_parser("junit").parse(doc)
        outcomes = [outcome(children) for _, cases in suites for children in cases]
        m = summary.metrics
        self.assertEqual((m["tests"], m["passed"], m["failures"], m["errors"], m["skipped"]),
                         (len(outcomes), outcomes.count("passed"), outcomes.count("failure"),
                          outcomes.count("error"), outcomes.count("skipped")))
        self.assertEqual(m["tests"], m["passed"] + m["failures"] + m["errors"] + m["skipped"])
        self.assertEqual(summary.finding_count, m["failures"] + m["errors"])
        self.assertEqual([f.rule for f in summary.findings],
                         [o for o in outcomes if o in ("error", "failure")][:ports.MAX_REPORT_FINDINGS])

    @BOUNDED
    @given(files=LCOV_FILES, claimed=st.integers(0, 10**6))
    def test_lcov_line_sets_round_trip_and_duplicate_records_merge(self, files: dict[str, list[dict[int, int]]],
                                                                  claimed: int) -> None:
        records = [(path, record) for path, recs in files.items() for record in recs]
        text = "".join(f"TN:\nSF:{path}\n" + "".join(f"DA:{line},{hits}\n" for line, hits in record.items())
                       + f"LF:{claimed}\nLH:{claimed}\nend_of_record\n" for path, record in records)
        summary = _report_parser("lcov").parse(text.encode())
        want = {}
        for path, recs in files.items():
            seen = {line for record in recs for line in record}
            covered = {line for record in recs for line, hits in record.items() if hits > 0}
            want[path] = ports.FileLineCoverage(frozenset(covered), frozenset(seen - covered))
        self._assert_line_coverage(summary, want)

    @BOUNDED
    @given(files=COVERAGE_PY_FILES, fmt=st.sampled_from([2, 3]))
    def test_coverage_py_line_sets_round_trip(self, files: dict[str, tuple[set[int], set[int]]], fmt: int) -> None:
        sets = {path: (executed, missing - executed) for path, (executed, missing) in files.items()}
        doc = {"meta": {"format": fmt}, "totals": {"percent_covered": 100}, "files": {path: {
            "executed_lines": sorted(executed), "missing_lines": sorted(missing), "excluded_lines": [0]}
            for path, (executed, missing) in sets.items()}}
        summary = _report_parser("coverage_py").parse(json.dumps(doc).encode())
        self._assert_line_coverage(summary, {path: ports.FileLineCoverage(frozenset(executed), frozenset(missing))
                                             for path, (executed, missing) in sets.items()})

    def _assert_line_coverage(self, summary: Any, want: dict[str, Any]) -> None:
        self.assertEqual(dict(summary.line_coverage), want)
        covered = sum(len(f.covered) for f in want.values())
        lines = covered + sum(len(f.missed) for f in want.values())
        self.assertEqual(dict(summary.metrics), {"file_count": len(want), "line_count": lines,
                                                 "covered_line_count": covered,
                                                 "line_coverage": None if lines == 0 else 100.0 * covered / lines,
                                             "changed_line_coverage": None, "changed_coverable_line_count": None,
                                             "changed_covered_line_count": None})
        if lines:
            self.assertTrue(0 <= summary.metrics["line_coverage"] <= 100)

    @BOUNDED
    @given(data=st.one_of(st.binary(max_size=200), JSON_VALUES.map(lambda v: json.dumps(v).encode()), JUNIT_FRAGMENTS,
                          LCOV_FRAGMENTS, COVERAGE_PY_FUZZ.map(lambda v: json.dumps(v).encode()),
                          st.sampled_from([b'{"version": "2.1.0", "runs": [{"results": [{"level": NaN}]}]}',
                                           b'{"schemaVersion": "2", "files": {}, "x": 1e999}'])))
    def test_any_bytes_parse_or_raise_only_report_parse_error(self, data: bytes) -> None:
        for parser_id in registries.REPORT_PARSER_REGISTRY.ids():
            try:
                summary = _report_parser(parser_id).parse(data)
            except ports.ReportParseError:
                continue
            self.assertLessEqual(len(summary.findings), ports.MAX_REPORT_FINDINGS)
            if summary.line_coverage is not None:
                self.assertTrue(all(not (f.covered & f.missed) for f in summary.line_coverage.values()))

    @BOUNDED
    @given(forest=OTEL_FOREST, data=st.data())
    def test_otel_traces_metrics_are_framing_order_and_id_encoding_invariant(
            self, forest: list[tuple[int, int, bool, frozenset[str], int]], data: Any) -> None:
        records: list[dict[str, Any]] = []
        for i, (trace, duration, error, keys, pick) in enumerate(forest):
            earlier = [r for r in records if r["trace"] == trace]
            records.append({"trace": trace, "id": i + 1, "parent": earlier[pick % len(earlier)]["id"]
                            if earlier and pick >= 0 else None, "duration": duration, "error": error, "keys": keys})

        def render(record: dict[str, Any], b64: tuple[bool, bool, bool], upper: bool) -> dict[str, Any]:
            def ident(value: int, size: int, as_b64: bool) -> str:
                raw = value.to_bytes(size, "big")
                return base64.b64encode(raw).decode() if as_b64 else (raw.hex().upper() if upper else raw.hex())

            span = {"traceId": ident(record["trace"] + 1, 16, b64[0]), "spanId": ident(record["id"], 8, b64[1]),
                    "startTimeUnixNano": "7", "endTimeUnixNano": 7 + record["duration"],
                    "attributes": [{"key": k, "value": {"stringValue": "v"}} for k in sorted(record["keys"])]}
            if record["parent"] is not None:
                span["parentSpanId"] = ident(record["parent"], 8, b64[2])
            if record["error"]:
                span["status"] = {"code": data.draw(st.sampled_from([2, "STATUS_CODE_ERROR"]))}
            return span

        def doc(spans: list[dict[str, Any]]) -> dict[str, Any]:
            return {"resourceSpans": [{"scopeSpans": [{"spans": spans}]}]}

        canonical = _report_parser("otel_traces").parse(json.dumps(doc([render(r, (False,) * 3, False)
                                                                         for r in records])).encode())
        order = data.draw(st.permutations(records))
        rendered = [render(r, data.draw(st.tuples(st.booleans(), st.booleans(), st.booleans())), data.draw(
            st.booleans())) for r in order]
        cuts = sorted(data.draw(st.sets(st.integers(1, max(len(rendered), 1)), max_size=4)) | {0, len(rendered)})
        lines = [json.dumps(doc(rendered[a:b])) for a, b in zip(cuts, cuts[1:], strict=False)] or [json.dumps(doc([]))]
        shuffled = _report_parser("otel_traces").parse("\n".join(lines).encode())
        m = shuffled.metrics
        self.assertEqual(dict(m), dict(canonical.metrics))
        self.assertEqual(dict(shuffled.attribute_presence or {}), dict(canonical.attribute_presence or {}))
        self.assertEqual((m["spans"], m["orphan_spans"], m["traces"]),
                         (len(records), 0, len({r["trace"] for r in records})))
        self.assertEqual(m["error_spans"], sum(r["error"] for r in records))
        self.assertLessEqual(m["error_spans"], m["spans"])
        self.assertEqual(shuffled.finding_count, m["error_spans"])
        self.assertEqual(dict(canonical.attribute_presence or {}),
                         {k: sum(k in r["keys"] for r in records) for r in records for k in r["keys"]})
        if records:
            self.assertLessEqual(m["p95_duration_ms"], m["duration_ms"])
            self.assertEqual(m["duration_ms"], max(r["duration"] for r in records) / 1e6)
        else:
            self.assertEqual((m["duration_ms"], m["p95_duration_ms"]), (None, None))


otlp = _load("metrics.otlp")
_OTLP_WS = st.sampled_from(["ws-a", "omnim-ai-factonio-ws-10", "é-ws"])
_OTLP_ID = st.sampled_from(["t_1", "t_2", "t_3", "", " ", "holdout/x"])
_OTLP_TS = st.one_of(st.none(), st.integers(-5, 2_000_000_000), st.floats(allow_nan=True, allow_infinity=True),
                     st.sampled_from(["2026-12-10T07:15:03Z", "1970-01-01T00:00:01.5Z", "bad", "2026-12-10T07:15:03"]))
_OTLP_TEXT = st.one_of(st.sampled_from(["build", "verify-code", "merge", "done", "archived", "running", "reject",
                                        "inconclusive", "timed_out", "mechanical_verify", "workstream_completed",
                                        "archive_workstream", "pass", "fail", "skipped", "holdout/s1"]),
                       st.text(max_size=12))
_OTLP_HOOK = st.tuples(st.one_of(st.text(max_size=8), st.none()), st.one_of(st.booleans(), st.none()),
                       st.one_of(st.none(), st.floats(-1, 1e4)))


@st.composite
def _otlp_card(draw: Any, workstream: str) -> Any:
    return otlp.CardFacts(draw(_OTLP_ID), workstream, phase=draw(_OTLP_TEXT), status=draw(_OTLP_TEXT),
                          verdict=draw(_OTLP_TEXT), unit=draw(_OTLP_TEXT), provider=draw(_OTLP_TEXT),
                          model=draw(_OTLP_TEXT), rigor=draw(st.sampled_from(["high", "standard", "x"])),
                          change_id=draw(st.one_of(st.none(), st.integers(-3, 10**20), st.text(max_size=4))),
                          head_sha=draw(st.sampled_from([None, "ab" * 20, "AB" * 20])), created_at=draw(_OTLP_TS),
                          started_at=draw(_OTLP_TS), completed_at=draw(_OTLP_TS), last_run_ended_at=draw(_OTLP_TS),
                          last_run_outcome=draw(_OTLP_TEXT))


@st.composite
def _otlp_decision(draw: Any, workstream: str) -> Any:
    return otlp.DecisionFacts(draw(st.sampled_from(["d_1", "d_2", "d_3", "d_4", ""])), workstream, draw(_OTLP_TEXT),
                              draw(_OTLP_TS), phase=draw(_OTLP_TEXT), result=draw(_OTLP_TEXT), card_id=draw(_OTLP_ID),
                              duration_s=draw(st.one_of(st.none(), st.floats(-1, 1e5))),
                              hook_results=tuple(draw(st.lists(_OTLP_HOOK, max_size=3))))


@st.composite
def _otlp_workstream(draw: Any) -> Any:
    ws = draw(_OTLP_WS)
    return otlp.WorkstreamFacts(ws, repo=draw(st.sampled_from(["", "o/r", "bad repo", "holdout/r", "o/holdout",
                                                                "o/hold_out"])),
                                mode=draw(_OTLP_TEXT),
                                repo_url=draw(st.sampled_from([None, "https://h/o/r.git", "http://u:p@h/x",
                                                               "https://h/o/holdout.git", "https://holdout/o/r"])),
                                cards=tuple(draw(st.lists(_otlp_card(ws), max_size=4))),
                                decisions=tuple(draw(st.lists(_otlp_decision(ws), max_size=5))))


class TestOtlpEncoderProperties(unittest.TestCase):
    def _check_lines(self, lines: list[str], spans: int) -> None:
        metrics = _report_parser("otel_traces").parse(("\n".join(lines) + "\n").encode()).metrics
        self.assertEqual((metrics["spans"], metrics["orphan_spans"]), (spans, 0))
        for line in lines:
            for span in json.loads(line)["resourceSpans"][0]["scopeSpans"][0]["spans"]:
                self.assertRegex(span["traceId"] + span["spanId"], r"\A[0-9a-f]{48}\Z")
                self.assertNotIn(span["spanId"], ("0" * 16,))
                start, end = span["startTimeUnixNano"], span["endTimeUnixNano"]
                self.assertTrue(isinstance(start, str) and start.isdigit() and end.isdigit() and int(end) >= int(start))
                self.assertTrue(all(isinstance(e["timeUnixNano"], str) for e in span["events"]))
            self.assertNotIn("gen_ai.system", line)
            self.assertFalse(vocabulary.contains_holdout_reference(line), line)

    @BOUNDED
    @given(facts=_otlp_workstream(), version=st.one_of(st.none(), st.text(max_size=6)))
    def test_random_facts_encode_to_parseable_orphan_free_requests(self, facts: Any, version: Any) -> None:
        spans = otlp.project_workstream(facts)
        line = otlp.encode_line(otlp.encode_export_request(spans, service_version=version))
        self.assertEqual(line, otlp.encode_line(otlp.encode_export_request(otlp.project_workstream(facts),
                                                                           service_version=version)))
        self.assertEqual(sum(s.parent_span_id is None for s in spans), 1)
        live = [otlp.live_decision_spans(d) for d in {d.decision_id: d for d in facts.decisions}.values()]
        live += [otlp.live_card_run_spans(c, {"id": i, "started_at": c.started_at, "outcome": c.last_run_outcome}, e)
                 for i, c in enumerate({c.card_id: c for c in facts.cards}.values())
                 for e in otlp.LIVE_CARD_EVENTS]
        live_lines = [otlp.encode_line(otlp.encode_export_request(s, service_version=None)) for s in live if s]
        self._check_lines([line, *live_lines], len(spans) + sum(len(s) for s in live))

    @BOUNDED
    @given(traces=st.one_of(st.none(), st.text(max_size=40)), generic=st.one_of(st.none(), st.text(max_size=40)))
    def test_parsed_headers_are_injection_free_and_warnings_never_carry_values(self, traces: Any, generic: Any
                                                                              ) -> None:
        headers, warnings = otlp.parse_otlp_headers(traces, generic)
        self.assertEqual([k.lower() for k, _ in headers], sorted({k.lower() for k, _ in headers}))
        for key, value in headers:
            self.assertNotIn(key.lower(), otlp.RESERVED_HEADERS)
            self.assertFalse(any(ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F for c in key + value))
        for warning in warnings:
            self.assertNotIn("=", warning)

    @BOUNDED
    @given(value=st.one_of(st.text(max_size=40), st.from_regex(
        r"https?://([a-z@:]{1,8}|\[[0-9a-g:.%]{0,10}\])(:[0-9]{1,6})?(/[a-z0-9%?#/ ]{0,4}){0,3}", fullmatch=True)))
    def test_endpoint_errors_never_echo_and_urls_stay_single_slashed(self, value: str) -> None:
        try:
            endpoint = otlp.validate_otlp_endpoint(value)
        except ValueError as exc:
            self.assertEqual(str(exc), otlp._ENDPOINT_ERROR)
            return
        url = otlp.otlp_traces_url(endpoint)
        self.assertTrue(url.endswith("/v1/traces") and "//v1" not in url and "?" not in url and "#" not in url)
        self.assertNotIn("@", url.split("/")[2])
        self.assertIsNotNone(urllib.parse.urlsplit(url).hostname)


tlc = _load("adapters.formal.tlc")
TLC_RAW: dict[str, Any] = {"spec_path": "specs/Counter.tla", "module": "Counter", "invariants": ["Safe"],
                           "state_vars": ["n", "seen"], "set_vars": ["seen"],
                           "event_actions": {"init": [], "Inc": ["by"]}}
TLC_ANY = st.recursive(st.none() | st.booleans() | st.integers() | st.floats() | st.text(max_size=6),
                       lambda kids: st.lists(kids, max_size=3) | st.dictionaries(st.text(max_size=3), kids, max_size=3),
                       max_leaves=8)
TLA_IDENT = st.from_regex(r"[A-Za-z][A-Za-z0-9_]{0,10}", fullmatch=True).filter(tlc.is_tla_identifier)


class TestTlcFormalBackendProperties(unittest.TestCase):
    @BOUNDED
    @given(value=TLC_ANY, is_set=st.booleans())
    def test_tla_literal_renders_or_fails_closed_with_value_error(self, value: Any, is_set: bool) -> None:
        try:
            lit = tlc.tla_literal(value, is_set=is_set)
        except ValueError:
            return
        self.assertTrue(lit.isascii() and lit.isprintable(), lit)
        if is_set:
            self.assertTrue(lit.startswith("{") and lit.endswith("}"), lit)

    @BOUNDED
    @given(text=st.text(max_size=12), number=st.integers(-(2 ** 40), 2 ** 40), flag=st.booleans())
    def test_scalars_quote_cleanly_and_bools_never_render_as_ints(self, text: str, number: int, flag: bool) -> None:
        self.assertEqual(tlc.tla_literal(flag), "TRUE" if flag else "FALSE")
        if -(2 ** 31) <= number < 2 ** 31:
            self.assertEqual(tlc.tla_literal(number), str(number))
        else:
            with self.assertRaises(ValueError):
                tlc.tla_literal(number)
        clean = all(" " <= ch <= "~" and ch not in '"\\' for ch in text)
        if clean:
            self.assertEqual(tlc.tla_literal(text), f'"{text}"')
        else:
            with self.assertRaises(ValueError):
                tlc.tla_literal(text)

    @BOUNDED
    @given(values=st.one_of(st.lists(st.integers(-50, 50), max_size=6), st.lists(st.text("abc", max_size=3),
                                                                               max_size=6)))
    def test_set_literals_are_order_and_duplicate_invariant(self, values: list[Any]) -> None:
        lit = tlc.tla_literal(values, is_set=True)
        self.assertEqual(lit, tlc.tla_literal(list(reversed(values)) + values, is_set=True))
        self.assertEqual(lit.count(",") + (1 if values else 0), len(set(values)))

    @BOUNDED
    @given(key=st.sampled_from(sorted(tlc.CONFIG_KEYS | {"stutter_action", "backend", "extra"})), value=TLC_ANY)
    def test_config_validation_fails_closed_or_is_canonical_and_idempotent(self, key: str, value: Any) -> None:
        try:
            options = tlc.validate_tlc_config({**TLC_RAW, key: value})
        except ValueError:
            return
        self.assertNotIn(key, ("stutter_action", "backend", "extra"))
        self.assertEqual(tlc.validate_tlc_config(options), options)
        self.assertEqual(set(options), tlc.CONFIG_KEYS)
        stem = options["spec_path"].rpartition("/")[2][: -len(".tla")]
        self.assertEqual(stem, options["module"])
        names = [options["module"], options["init"], options["next"], *options["invariants"], *options["state_vars"]]
        self.assertTrue(all(tlc.is_tla_identifier(n) for n in names), names)

    @BOUNDED
    @given(name=TLA_IDENT, reserved=st.sampled_from(sorted(tlc.TLA_RESERVED | tlc.INTERNAL_NAMES | {"_ft_k"})),
           slot=st.sampled_from(["module", "init", "next", "invariants", "state_vars"]))
    def test_identifiers_are_accepted_and_reserved_words_rejected_in_every_slot(self, name: str, reserved: str,
                                                                               slot: str) -> None:
        def config(ident: str) -> dict[str, Any]:
            if slot == "module":
                return {**TLC_RAW, "module": ident, "spec_path": f"specs/{ident}.tla"}
            return {**TLC_RAW, slot: [ident] if slot in ("invariants", "state_vars") else ident, "set_vars": []}

        if slot != "state_vars" or formal.is_identifier(name):
            self.assertEqual(tlc.validate_tlc_config(config(name))[slot], [name] if slot in ("invariants",
                                                                                         "state_vars") else name)
        with self.assertRaises(ValueError):
            tlc.validate_tlc_config(config(reserved))


harness_reports = _load("harness.reports")
any_match = _load("harness.schema_parts.glob_fields").any_match
MUTATION_KEYS = ("min_mutation_score", "max_pending_count", "max_survived_count", "max_no_coverage_count")
BOUND = st.one_of(st.none(), st.integers(min_value=0, max_value=100), st.floats(min_value=0, max_value=100))


def _passes(key: str, limit: Any, value: Any) -> bool:
    if limit is None:
        return True
    if value is None:
        return False
    return value >= limit if key.startswith("min_") else value <= limit


class TestReportGateProperties(unittest.TestCase):
    def _config(self, thresholds: dict[str, Any]) -> Any:
        return registries.validate_report_config({"parser": "mutation_v2", "path": "m.json", "thresholds": thresholds},
                                                 hook_kind="mutation")

    @BOUNDED
    @given(thresholds=st.dictionaries(st.sampled_from(MUTATION_KEYS), BOUND),
           metrics=st.fixed_dictionaries({k.split("_", 1)[1]: BOUND for k in MUTATION_KEYS}))
    def test_a_report_passes_iff_every_bounded_threshold_holds(self, thresholds: dict[str, Any],
                                                                 metrics: dict[str, Any]) -> None:
        config = self._config(thresholds)
        res = harness_reports.evaluate_report(config, ports.ReportSummary("mutation_v2", metrics, (), 0))
        failing = [k for k, limit in config.thresholds.items() if not _passes(k, limit, metrics[k.split("_", 1)[1]])]
        self.assertEqual(res["ok"], not failing)
        self.assertEqual(len(res["violations"]), len(failing))
        self.assertEqual(res["thresholds"], dict(sorted(config.thresholds.items())))

    @BOUNDED
    @given(base=st.dictionaries(st.sampled_from(MUTATION_KEYS), BOUND),
           live=st.dictionaries(st.sampled_from(MUTATION_KEYS), BOUND))
    def test_loosening_is_exactly_a_weakened_effective_threshold(self, base: dict[str, Any],
                                                                 live: dict[str, Any]) -> None:
        hook = {"name": "m", "kind": "mutation", "command": "x"}
        report = {"parser": "mutation_v2", "path": "m.json"}
        found = harness_reports.report_loosening([{**hook, "report": {**report, "thresholds": base}}],
                                                 [{**hook, "report": {**report, "thresholds": live}}])
        b, lv = self._config(base).thresholds, self._config(live).thresholds
        looser = sorted(k for k in MUTATION_KEYS if b[k] is not None and (
            lv[k] is None or (lv[k] < b[k] if k.startswith("min_") else lv[k] > b[k])))
        self.assertEqual(sorted(k for k in MUTATION_KEYS if any(f"`{k}`" in f["reason"] for f in found)), looser)
        self.assertEqual(len(found), len(looser))
        # An unchanged report is never a finding.
        self.assertEqual(harness_reports.report_loosening([{**hook, "report": {**report, "thresholds": base}}],
                                                          [{**hook, "report": {**report, "thresholds": base}}]), [])

    @BOUNDED
    @given(files=st.dictionaries(st.sampled_from(["a.py", "./a.py", "b.py", "/repo/c.py"]),
                                 st.dictionaries(st.integers(1, 12), st.booleans(), max_size=8), min_size=1),
           changed=st.dictionaries(st.sampled_from(["a.py", "b.py", "c.py", "d.py"]),
                                   st.one_of(st.none(), st.frozensets(st.integers(1, 12), max_size=8))),
           pick=st.integers(0, 1000))
    def test_changed_line_coverage_is_bounded_vacuously_full_and_monotone(
            self, files: dict[str, dict[int, bool]], changed: dict[str, Any], pick: int) -> None:
        def run(line_data: dict[str, dict[int, bool]]) -> Any:
            cov = {path: ports.FileLineCoverage(frozenset(n for n, hit in lines.items() if hit),
                                                frozenset(n for n, hit in lines.items() if not hit))
                   for path, lines in line_data.items()}
            summary = ports.ReportSummary("lcov", {}, (), 0, cov)
            return harness_reports.apply_changed_line_coverage(summary, changed, ("/repo",))

        res = run(files)
        pct, coverable = res.metrics["changed_line_coverage"], res.metrics["changed_coverable_line_count"]
        self.assertTrue(0.0 <= pct <= 100.0)
        self.assertEqual(res.finding_count, coverable - res.metrics["changed_covered_line_count"])
        if coverable == 0:
            self.assertEqual(pct, 100.0)
        uncovered = [(f.path, f.line) for f in res.findings]
        if uncovered:  # covering one uncovered changed line (in every report key of its file) never lowers coverage
            rel, line = uncovered[pick % len(uncovered)]
            hit = {path: {n: h or (n == line and harness_reports.report_rel_path(path, ("/repo",)) == rel)
                          for n, h in lines.items()} for path, lines in files.items()}
            self.assertGreater(run(hit).metrics["changed_line_coverage"], pct)


FIXTURE_POOL = ("fixtures/a/**", "fixtures/b.json", "data/*.csv")
JOURNEY_VARIED_KEYS = ("cache", "ceiling", "end_boundary", "fixtures", "samples", "target", "target_comparison",
                       "trigger", "workload")


@st.composite
def _journey_contract(draw: Any) -> dict[str, Any]:
    """A valid `statistic: max` journey over small field domains (so equal, tighter and looser edits all occur)."""
    raw: dict[str, Any] = {
        "id": "j", "trigger": draw(st.sampled_from(("open", "reopen"))),
        "end_boundary": {"description": "rows", "signal": draw(st.sampled_from(("rows", "spinner")))},
        "scope": "proxy", "proxy_of": "desktop", "provider": "none", "phase": "completion",
        "cache": draw(st.sampled_from(("cold", "warm"))), "metric": "latency", "statistic": "max", "unit": "ms",
        "target": draw(st.sampled_from((500, 999.5, 1000))), "target_comparison": draw(st.sampled_from(("le", "lt"))),
        "workload": {"description": "home", "scale": {"rows": draw(st.integers(1, 3))}}, "concurrency": 1,
        "environment": "ci", "probe": "tools/probe.py",
        "samples": {"min": draw(st.integers(1, 3)), "warmup": 0, "max_failures": draw(st.integers(0, 2)),
                    "timeout_ms": draw(st.sampled_from((100, 100.5, 200)))},
        "fixtures": sorted(draw(st.sets(st.sampled_from(FIXTURE_POOL)))),
    }
    if draw(st.booleans()):
        raw["ceiling"] = {"value": draw(st.sampled_from((2000, 2500))), "owner": draw(st.sampled_from(("a", "b"))),
                          "reason": "r", "review_by": draw(st.sampled_from(("2027-01-01", "2027-02-01")))}
    return raw


@st.composite
def _journey_pair(draw: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """A base journey and a live one redrawing one or two of its varied top-level fields, so single weakenings and
    tightenings are common."""
    base, other = draw(_journey_contract()), draw(_journey_contract())
    live = copy.deepcopy(base)
    for key in draw(st.sets(st.sampled_from(JOURNEY_VARIED_KEYS), min_size=1, max_size=2)):
        if key in other:
            live[key] = other[key]
        else:
            live.pop(key, None)
    return base, live


class TestJourneyLooseningProperties(unittest.TestCase):
    @settings(max_examples=500, deadline=None, derandomize=True, database=None)
    @given(pair=_journey_pair())
    def test_no_finding_iff_identity_is_equal_and_no_bound_is_weaker(
            self, pair: tuple[dict[str, Any], dict[str, Any]]) -> None:
        def hooks(journey: dict[str, Any]) -> list[dict[str, Any]]:
            return [{"name": "h", "kind": "custom", "command": "x",
                     "report": {"parser": "journey_perf", "path": "j.json", "journeys": [journey]}}]

        b, lv = pair
        found = harness_reports.journey_loosening(hooks(b), hooks(lv), [], match=any_match)
        bs, ls, bc, lc = b["samples"], lv["samples"], b.get("ceiling"), lv.get("ceiling")
        weaker = {
            "identity": any(b[k] != lv[k] for k in ("trigger", "end_boundary", "cache")),
            "target": lv["target"] > b["target"],
            "comparison": (b["target_comparison"], lv["target_comparison"]) == ("lt", "le"),
            "samples": (ls["min"] < bs["min"] or ls["max_failures"] > bs["max_failures"]
                        or ls["timeout_ms"] > bs["timeout_ms"]),
            "scale": lv["workload"]["scale"]["rows"] < b["workload"]["scale"]["rows"],
            "fixtures": not set(b["fixtures"]) <= set(lv["fixtures"]),
            "ceiling": lc is not None and (bc is None or lc["value"] > bc["value"]
                                           or lc["review_by"] > bc["review_by"]),
        }
        self.assertEqual(found == [], not any(weaker.values()), (found, weaker))
        self.assertTrue(all(set(f) == {"hook", "journey", "reason"} and f["hook"] == "h" for f in found))
        self.assertEqual(harness_reports.journey_loosening(hooks(b), hooks(b), [], match=any_match), [])
        # Pinned paths: a change to the probe is always one more finding, whatever the contract edit.
        pinned = harness_reports.journey_loosening(hooks(b), hooks(lv), ["tools/probe.py"], match=any_match)
        self.assertEqual(len(pinned), len(found) + 1)


dep_policy = _load("harness.dep_policy")
KEY_VALUE = st.one_of(ANY_TEXT, st.integers(), st.lists(st.integers(), max_size=3))
LINK_PART = st.sampled_from(["..", ".", "a", "b", ".git", ".factonio", ".GIT", ".Factonio", ""])


class _UnsafeChain(Exception):
    pass


def _reference_resolve(physical: list[str], target: str, links: dict[str, str], fold: bool,
                       budget: list[int]) -> list[str]:
    """Bounded POSIX-style resolution of ``target`` from the directory ``physical``: each link found in ``links``
    (keys case-folded when ``fold``) expands recursively from its own parent, all sharing one hop ``budget``."""
    for comp in (p for p in target.split("/") if p not in ("", ".")):
        if comp == "..":
            if not physical:
                raise _UnsafeChain
            physical = physical[:-1]
            continue
        candidate = [*physical, comp]
        if candidate[0].lower() in (".git", ".factonio"):
            raise _UnsafeChain
        key = "/".join(candidate)
        link = links.get(key.lower() if fold else key)
        if link is None:
            physical = candidate
            continue
        budget[0] -= 1
        if budget[0] < 0:
            raise _UnsafeChain
        physical = _reference_resolve(physical, link, links, fold, budget)
    return physical


def _reference_chain_safe(links: dict[str, str], root: str) -> bool:
    """An independent reference for `dep_policy.symlink_chain_verdict` past the single-link checks: folded
    collisions, and escapes, protected tops or more than `MAX_SYMLINK_HOPS` links (the starting one included) in
    an exact-case or a case-folded resolution, are unsafe."""
    exact = {f"{root}/{rel}": target for rel, target in links.items()}
    folded = {k.lower(): v for k, v in exact.items()}
    try:
        for rel, target in links.items():
            for table, fold in ((exact, False), (folded, True)):
                _reference_resolve(f"{root}/{rel}".split("/")[:-1], target, table, fold,
                                   [dep_policy.MAX_SYMLINK_HOPS - 1])
    except _UnsafeChain:
        return False
    return len(folded) == len(links)


class TestDepPolicyProperties(unittest.TestCase):
    """`harness.dep_policy`: key determinism and sensitivity, lexical symlink containment, eviction caps, receipt
    totality."""

    @BOUNDED
    @given(inputs=st.fixed_dictionaries({k: KEY_VALUE for k in dep_policy.KEY_FIELDS}),
           field=st.sampled_from(dep_policy.KEY_FIELDS), other=KEY_VALUE)
    def test_snapshot_key_is_deterministic_and_sensitive_to_every_input(self, inputs: dict[str, Any], field: str,
                                                                         other: Any) -> None:
        key = dep_policy.snapshot_key(inputs)
        self.assertEqual(key, dep_policy.snapshot_key(dict(reversed(list(inputs.items())))))
        changed = dep_policy.snapshot_key({**inputs, field: other})
        self.assertEqual(changed == key, json.dumps(other, sort_keys=True) == json.dumps(inputs[field], sort_keys=True))

    @BOUNDED
    @given(rel=st.lists(st.sampled_from(["a", "b", "c"]), min_size=1, max_size=4).map("/".join),
           root=st.lists(st.sampled_from(["node_modules", "web", "x"]), min_size=1, max_size=3).map("/".join),
           target=st.lists(LINK_PART, min_size=1, max_size=6).map("/".join))
    def test_symlink_verdict_matches_a_lexical_model(self, rel: str, root: str, target: str) -> None:
        import itertools
        import posixpath

        verdict = dep_policy.entry_verdict("symlink", rel, target, root)
        names = [p for p in target.split("/") if p not in ("", ".")]
        ups = len(list(itertools.takewhile(lambda p: p == "..", names)))
        leading_only = ".." not in names[ups:]
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(f"{root}/{rel}"), target)) if target else ""
        safe = (bool(target) and not target.startswith("/") and leading_only and resolved != ".."
                and not resolved.startswith("../") and resolved.split("/")[0].lower() not in (".git", ".factonio"))
        self.assertEqual(verdict is None, safe, (rel, root, target, resolved))
        if verdict is not None:
            self.assertEqual(verdict, "unsafe_symlink")
        for kind in ("dir", "file"):
            self.assertIsNone(dep_policy.entry_verdict(kind, rel, None, root))

    @BOUNDED
    @given(rows=st.dictionaries(st.text(alphabet="abcdef", min_size=1, max_size=3),
                                st.tuples(st.integers(0, 100), st.integers(0, 50)), max_size=8),
           busy=st.sets(st.text(alphabet="abcdef", min_size=1, max_size=3), max_size=4),
           max_entries=st.integers(1, 8), max_bytes=st.integers(0, 200), now=st.integers(0, 100))
    def test_eviction_respects_caps_lru_order_and_busy_keys(self, rows: dict[str, tuple[int, int]], busy: set[str],
                                                           max_entries: int, max_bytes: int, now: int) -> None:
        entries = [{"key": k, "last_used": t, "bytes": b} for k, (t, b) in rows.items()]
        out = dep_policy.eviction_plan(entries, busy, max_entries, max_bytes, now)
        self.assertEqual(len(out), len(set(out)))
        self.assertTrue(set(out) <= set(rows) - busy)
        kept = [e for e in entries if e["key"] not in out]
        within = len(kept) <= max_entries and sum(e["bytes"] for e in kept) <= max_bytes
        self.assertTrue(within or all(e["key"] in busy for e in kept))
        order = sorted((e for e in entries if e["key"] not in busy), key=lambda e: (min(e["last_used"], now), e["key"]))
        self.assertEqual(out, [e["key"] for e in order[:len(out)]])
        if out:  # minimal: dropping the last victim would leave a cap exceeded
            last = out[-1]
            more = [e for e in entries if e["key"] not in out or e["key"] == last]
            self.assertTrue(len(more) > max_entries or sum(e["bytes"] for e in more) > max_bytes)

    @BOUNDED
    @given(raw=st.one_of(st.none(), FIELD_VALUE, st.dictionaries(
        st.sampled_from(["status", "reason", "trees", "hydrated", "sealed", "path"]),
        st.one_of(FIELD_VALUE, st.sampled_from([*dep_policy.DEP_CACHE_STATUSES, *dep_policy.REASONS])), max_size=6)))
    def test_receipt_is_total_fixed_key_and_idempotent(self, raw: Any) -> None:
        out = dep_policy.normalize_dep_cache_receipt(raw)
        self.assertEqual(sorted(out), ["hydrated", "reason", "sealed", "status", "trees"])
        self.assertIn(out["status"], dep_policy.DEP_CACHE_STATUSES)
        self.assertTrue(out["reason"] is None or out["reason"] in dep_policy.REASONS)
        self.assertTrue(all(type(out[k]) is int for k in ("trees", "hydrated", "sealed")))
        self.assertTrue(0 <= out["hydrated"] + out["sealed"] <= out["trees"] <= 8)
        self.assertEqual(dep_policy.normalize_dep_cache_receipt(out), out)

    @BOUNDED
    @given(rel=st.lists(st.sampled_from(["a", "b", "nm"]), min_size=1, max_size=3).map("/".join),
           dirs=st.lists(st.lists(st.sampled_from(["a", "b", "nm"]), min_size=1, max_size=2).map("/".join),
                         max_size=3))
    def test_prunes_agrees_with_the_discovery_filter(self, rel: str, dirs: list[str]) -> None:
        self.assertEqual(dep_policy.prunes(rel, dirs), harness_schema.pruned_path_filter((), dirs)(rel + "/"))

    @BOUNDED
    @given(links=st.dictionaries(st.sampled_from(["a", "b", "A", "c/d", "c/e", "up", "UP"]),
                                 st.lists(st.sampled_from(["..", ".", "a", "b", "A", "c", "d", "up", "UP", ".git",
                                                           ".GIT", ".factonio", ".Factonio", "node_modules", "x"]),
                                          min_size=1, max_size=5).map("/".join), max_size=6),
           root=st.sampled_from(["node_modules", "web/node_modules"]))
    def test_symlink_chain_verdict_agrees_with_a_reference_resolver(self, links: dict[str, str], root: str) -> None:
        verdict = dep_policy.symlink_chain_verdict(links, root)
        self.assertIn(verdict, (None, "unsafe_symlink"))
        self.assertEqual(verdict, dep_policy.symlink_chain_verdict(dict(reversed(list(links.items()))), root))
        single_ok = all(dep_policy.entry_verdict("symlink", r, t, root) is None for r, t in links.items())
        self.assertEqual(verdict is None, single_ok and _reference_chain_safe(links, root), (links, root))
        ups = "/".join([".."] * (root.count("/") + 2))  # from <root>/zz back to the checkout root
        for extra in ({"zz1": "zz2", "zz2": "zz1"}, {"zz": "zz"}, {"zz/up": ups, "zz/x": "up/.GIT/config"},
                      {"zz/up": ups, "zz/x": "UP/.factonio"},
                      {"zz/q": "safe", "zz/Q/x": f"../{ups}", "zz/y": "Q/x/.git"}):
            self.assertEqual(dep_policy.symlink_chain_verdict({**links, **extra}, root), "unsafe_symlink", extra)

    @BOUNDED
    @given(edges=st.lists(st.integers(-1, 8), min_size=1, max_size=8))
    def test_acyclic_workspace_chains_are_never_rejected(self, edges: list[int]) -> None:
        # link i points at an earlier link or (-1) out of the tree into the workspace `packages/`
        links = {f"@s/l{i}": f"l{min(j, i - 1)}" if j >= 0 and i else f"../../packages/p{i}"
                 for i, j in enumerate(edges)}
        links[".bin/cli"] = f"../@s/l{len(edges) - 1}/bin.js"
        self.assertIsNone(dep_policy.symlink_chain_verdict(links, "node_modules"), links)


class TestDirtyStatusProperties(unittest.TestCase):
    @BOUNDED
    @given(records=st.lists(st.tuples(
        st.sampled_from(["??", " M", "M ", "A ", "!!", "D ", "UU"]),
        st.one_of(st.sampled_from([".worktrees", ".worktrees/", ".worktreesx", ".worktrees-old/", "sub/.worktrees/x",
                                   "./.worktrees/x", "/.worktrees/x", ".Worktrees/x"]),
                  REL_PATH.map(lambda p: ".worktrees/" + p), REL_PATH)), max_size=8))
    def test_only_untracked_top_level_worktrees_records_are_tolerated(self, records: list[tuple[str, str]]) -> None:
        status = "".join(f"{code} {path}\0" for code, path in records)
        dirty = git_cli.dirty_status_entries(status)
        managed = [r for r in records if r[0] == "??" and (r[1] in (".worktrees", ".worktrees/")
                                                            or r[1].startswith(".worktrees/"))]
        self.assertEqual(dirty, [r for r in records if r not in managed])
        self.assertTrue(all(code != "??" for code, path in dirty if path.startswith(".worktrees/")))
        self.assertEqual(git_cli.dirty_status_entries("".join(f"{c} {p}\0" for c, p in dirty)), dirty)


STORAGE_FACT = st.one_of(st.none(), st.booleans(), st.integers(-5, 5000), st.text(max_size=12),
                         st.sampled_from(["supported", "unsupported", "cross_device", "unknown"]),
                         st.lists(st.integers(), max_size=2))
STORAGE_FACT_NAMES = ["checkout_fs_matches_cache", "work_root_fs_matches_cache", "work_root_unusable", "cow_clone",
                      "js_lockfile_packages", "js_lockfile_over_cap", "npm_install", "playwright",
                      "playwright_cache_configured", "unrelated"]


class TestStorageAdvisoryProperties(unittest.TestCase):
    """`profiles.storage_advisories`: total, deterministic, canonical-order and duplicate-free over any facts; the
    static subset is a filter of it; `memory_backed_mount` is total over arbitrary mountinfo text."""

    @BOUNDED
    @given(facts=st.one_of(st.dictionaries(st.sampled_from(STORAGE_FACT_NAMES), STORAGE_FACT), STORAGE_FACT))
    def test_advisories_are_total_deterministic_and_canonical(self, facts: Any) -> None:
        codes = harness_profiles.storage_advisories(facts)
        self.assertEqual(codes, harness_profiles.storage_advisories(facts))
        self.assertEqual(codes, [c for c in harness_profiles.STORAGE_ADVISORY_CODES if c in codes])
        static = harness_profiles.static_storage_advisories(facts)
        self.assertEqual(static, [c for c in codes if c in harness_profiles.STATIC_STORAGE_ADVISORIES])
        if isinstance(facts, dict):
            reordered = dict(reversed(list(facts.items())))
            self.assertEqual(harness_profiles.storage_advisories(reordered), codes)
            self.assertEqual("cross_fs_checkout_cache" in codes, facts.get("checkout_fs_matches_cache") is False)

    @BOUNDED
    @given(text=st.text(alphabet=st.sampled_from(list("0123456789 -/\\atmpfsr\n")), max_size=200),
           path=st.sampled_from(["/", "/tmp", "/tmp/x", "/a b", "/var/tmp"]))
    def test_memory_backed_mount_is_total(self, text: str, path: str) -> None:
        self.assertIn(harness_profiles.memory_backed_mount(text, path), (None, True, False))



# --- Cold sidebar read: every fast path equals the base implementation it replaces ----------------------------------
# Each `_base_*` oracle below is the pre-optimization implementation, kept verbatim over the unchanged primitives.
stamps = _load("verification.panel_parts.stamps")
refs = _load("verification.panel_parts.refs")
audit = _load("trail.audit")
trail_store = _load("trail.store")
ledger = _load("projections.ledger")
ws_core = _load("metrics.workstream_summary.core")
card_memo = _load("metrics.card_memo")
_BASE_SECTION_HEADING_RE = re.compile(r"^[ \t]*##(?:[ \t]|$)", re.MULTILINE)
COLD_PIECES = st.sampled_from([
    "\r", "\n", "\r\n", "\t", " ", "  ", "#", "##", "## ", "##\t", " ## x", "###", "!", "/", "x", "ab", "`", "_", "-",
    "## Request", "## unit", "## Brief\n", "- Unit: ", "- Unit: `u-1`", "- Unit: u-2", "- Unit: bad slug", "- Unit: `holdout`",
    "https://", "https://github.com/", "/pull/", "https://gitlab.example/g/sub/r/-/merge_requests/4", "/-/merge_requests/",
    "https://github.com/o/r/pull/7", "o/r#12", "g/s/r!3", "a/b#0", "[x](https://github.com/o/r/pull/9)", "(o/r#5)",
    "- Mode: `perf`", "- Workstream Mode: `investigate`", "- Investigation report path: `r.md`", " Contract (",
    "## Performance Contract (benchmark-checklist)", "## Investigation Contract (read-only)", "[define] [investigate]",
    "holdout", "HOLDOUT/s1.md", "h\u200bo\u200bldout", "ｈｏｌｄｏｕｔ", "ho\x1b[31mldout", "\x1b]0;x\x07", "\x1b", "\x00",
    "\x07", "\x7f", "\x85", "\u2028", "\u00a0", "é", "ſ", "\u212a", "\ud800", "~/", "C:\\x", "\\", ".hermes", "HERMES_HOME",
    "Plugin-Data", "/home/u", "=/tmp/x", "skip", " test", "skip-test", "Skip_Gate", "gate_loosening", "checks_skipped",
    "force merge", "raise\ttimeout", "\\u0076", '"verdict"', "decision_kind", "factonio:build", "FACTONIO:VERIFY-CODE",
])
COLD_TEXT = st.lists(st.one_of(COLD_PIECES, st.text(max_size=4)), max_size=14).map("".join)


def _base_card_header_block(body: Any) -> str:
    if not isinstance(body, str):
        return ""
    text = body.replace("\r\n", "\n").replace("\r", "\n")
    if stamps._UNTRUSTED_HEADING_RE.match(text):
        return ""
    cut = next((m.start() for m in _BASE_SECTION_HEADING_RE.finditer(text) if m.start() > 0), len(text))
    return text[:cut]


def _base_pr_ref_from_text(task: dict[str, Any]) -> Optional[dict[str, Any]]:
    blob = f"{task.get('title') or ''}\n{task.get('body') or ''}\n{task.get('result') or ''}"
    for tok in refs._TEXT_TOKEN_RE.finditer(blob):
        found = refs._change_url_target((tok.group(1) or tok.group(0)).strip(refs._TOKEN_WRAPPERS))
        if found:
            return found
    for word in blob.split():
        m_ref = refs._PR_REF_RE.search(word.partition("://")[0])
        if m_ref:
            return refs._change_target(m_ref.group(1), int(m_ref.group(2)), None)
    return None


def _base_parse_json_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x) for x in raw]
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(x) for x in parsed]
        except ValueError:
            pass
    return []


def _base_unit_slug_anywhere(text: Any) -> Optional[str]:
    if not isinstance(text, str):
        return None
    raws = [m.group(1) for regex in (stamps.UNIT_STAMP_RE, stamps.UNIT_BARE_RE) for m in regex.finditer(text)]
    slugs = {verification._unit_or_none(raw) for raw in raws}
    return slugs.pop() if len(slugs) == 1 and None not in slugs else None


def _base_mode_from_headings(body: str) -> Optional[str]:
    lines = {line.rstrip() for line in body.splitlines()}
    return next((k for heading, k in stamps.MODE_HEADINGS if heading in lines), None)


def _base_parse_workstream_mode(task: dict[str, Any], runs: Optional[list[dict[str, Any]]] = None
                                ) -> Optional[dict[str, Any]]:
    body = str(task.get("body") or "")
    header = _base_card_header_block(body)
    m = verification._MODE_LINE_RE.search(header)
    if m and m.group(1) in vocabulary.WORKSTREAM_MODES:
        mode: Optional[str] = m.group(1)
    elif "[define] [investigate]" in str(task.get("title") or "").lower():
        mode = "investigate"
    else:
        mode = _base_mode_from_headings(body)
    if mode is None:
        return None
    report_path = None
    if mode == "investigate":
        rm = verification._REPORT_LINE_RE.search(header)
        if rm:
            report_path = rm.group(1).strip()
        elif runs:
            meta_path = refs.parse_json_dict(runs[-1].get("metadata")).get("report_path")
            report_path = meta_path.strip() if isinstance(meta_path, str) and meta_path.strip() else None
    return {"mode": mode, "report_path": report_path}


def _base_normalize_card_phase(phase: Any) -> str:
    key = vocabulary._phase_key(phase, "phase")
    key = vocabulary.CARD_PHASE_ALIASES.get(key, key)
    if key not in vocabulary.CARD_PHASES:
        raise ValueError(key)
    return key


def _base_metadata_verdict(runs: list[dict[str, Any]]) -> Optional[str]:
    last = runs[-1] if runs else {}
    verdict = str(refs.parse_json_dict(last.get("metadata")).get("verdict") or "").strip().lower()
    return "inconclusive" if verdict in vocabulary.INCONCLUSIVE_VERDICTS else verdict or None


def _base_has_holdout_reference(text: str) -> bool:
    return bool(vocabulary.HOLDOUT_RE.search(vocabulary.fold_text(text))
                or vocabulary.HOLDOUT_RE.search(vocabulary.fold_text_plain(text)))


def _base_public_key(key: Any) -> bool:
    return not _base_has_holdout_reference(str(key)) and (not isinstance(key, str) or _base_is_utf8_text(key))


def _base_is_utf8_text(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _base_scrub_public(value: Any) -> Any:
    if isinstance(value, str):
        if _base_has_holdout_reference(str(value or "")):
            return vocabulary.HOLDOUT_REDACTED
        return value if _base_is_utf8_text(value) else value.encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {k: _base_scrub_public(v) for k, v in value.items() if _base_public_key(k)}
    if isinstance(value, (list, tuple)):
        return [_base_scrub_public(v) for v in value]
    return value


def _base_is_host_path_value(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    text = value.strip()
    return bool(vocabulary._HOST_PATH_START_RE.match(text) or vocabulary._HOST_PATH_MARKER_RE.search(text)
                or vocabulary._HOST_PATH_TOKEN_RE.search(text))


def _base_clip_line(value: Any, limit: int) -> Optional[str]:
    if not isinstance(value, str) or _base_has_holdout_reference(value):
        return None
    folded = "".join(" " if ch.isspace() or unicodedata.category(ch)[0] == "C" else ch for ch in value)
    s = re.sub(" +", " ", folded).strip()
    return f"{s[:limit - 1].rstrip()}…" if len(s) > limit else s or None


def _base_clean_token(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or any(ch.isspace() or unicodedata.category(ch).startswith("C") for ch in text):
        return None
    return text


def _base_norm_token_text(text: str) -> str:
    return re.sub(r"[\s\-]+", "_", text.lower())


def _base_gate_loosening_tokens(row: dict[str, Any], evidence: Any, decision_l: str, result_l: str) -> list[str]:
    if audit._receipt_gate_check_exempt(evidence, decision_l, result_l):
        evidence = {k: v for k, v in evidence.items() if k != "gate_loosening"}
    if audit._is_non_enacting(decision_l.strip(), result_l):
        keys = {_base_norm_token_text(str(k)) for k, v in evidence.items() if audit._truthy_flag(v)}
        return [t for t in vocabulary.GATE_LOOSENING_TOKENS if _base_norm_token_text(t) in keys]
    asserted = {k: v for k, v in evidence.items() if v is not None and v is not False}
    haystack = _base_norm_token_text(" ".join([str(row["decision"] or ""), str(row["why"] or ""),
                                               str(row["result"] or ""), json.dumps(asserted, sort_keys=True, default=str)]))
    return [t for t in vocabulary.GATE_LOOSENING_TOKENS if _base_norm_token_text(t) in haystack]


def _either(fn: Any, *args: Any) -> Any:
    try:
        return ("ok", fn(*args))
    except ValueError as exc:
        return ("raises", type(exc))


COLD_EVIDENCE_VALUES = st.one_of(st.none(), st.booleans(), st.integers(-2, 3), COLD_TEXT,
                                 st.just({"loosened": False}), st.just({"loosened": True}),
                                 st.lists(COLD_TEXT, max_size=2), st.dictionaries(COLD_TEXT, COLD_TEXT, max_size=2))
COLD_EVIDENCE = st.dictionaries(st.one_of(COLD_PIECES, COLD_TEXT), COLD_EVIDENCE_VALUES, max_size=5)
COLD_DECISIONS = st.sampled_from(["mechanical_verify", "deterministic_verify", "note", "correction", "spawn_build",
                                  "verify_panel_consensus", "merge_pr", "skip_design_phase", "Force-Merge", ""])
COLD_RESULTS = st.sampled_from(["pass", "fail", "pending", "refused", "reject", "", " Escalate "])


class TestColdReadFastPathProperties(unittest.TestCase):
    """Every cold-read fast path returns exactly what the base implementation returns, for every input."""

    @BOUNDED
    @given(body=st.one_of(COLD_TEXT, st.none(), st.integers()), title=COLD_TEXT, result=COLD_TEXT,
           skills=st.one_of(COLD_TEXT, st.lists(COLD_TEXT, max_size=2).map(json.dumps),
                            COLD_TEXT.map(lambda t: f'["{t}"]'), st.lists(COLD_TEXT, max_size=2)))
    def test_card_header_and_stamp_parsers_match_base(self, body: Any, title: str, result: str, skills: Any) -> None:
        self.assertEqual(stamps.card_header_block(body), _base_card_header_block(body))
        self.assertEqual(verification.unit_slug_anywhere(body), _base_unit_slug_anywhere(body))
        self.assertEqual(stamps.parse_json_list(skills), _base_parse_json_list(skills))
        text = body if isinstance(body, str) else ""
        task = {"id": "t1", "title": title, "body": text, "result": result, "skills": skills}
        self.assertEqual(refs.pr_ref_from_text(task), _base_pr_ref_from_text(task))
        self.assertEqual(verification.parse_workstream_mode(task), _base_parse_workstream_mode(task))
        # Reusing a header must preserve the full-body fallback parsers.
        runs = [{"id": 1, "metadata": json.dumps({"verdict": result})}]
        self.assertEqual(card_memo.targets_once(task, runs, {}), verification.card_targets(task, runs))
        self.assertEqual(card_memo.workstream_mode_once(task, runs, {}), verification.parse_workstream_mode(task, runs))

    @BOUNDED
    @given(raw=st.one_of(COLD_TEXT, st.dictionaries(st.sampled_from(["verdict", "x"]), COLD_TEXT).map(json.dumps),
                         st.just('{"\\u0076erdict": "reject"}'), st.none(), st.just({"verdict": " Inconclusive "})),
           outcome=st.sampled_from([None, "", "changes_requested", "inconclusive", "done"]),
           phase=st.sampled_from(["build", "verify-code", "verify-behavior", "define", "other"]),
           status=st.sampled_from(["done", "running", "blocked"]))
    def test_metadata_verdict_matches_base(self, raw: Any, outcome: Any, phase: str, status: str) -> None:
        runs = [{"metadata": raw, "outcome": outcome}]
        self.assertEqual(verification._metadata_verdict(runs), _base_metadata_verdict(runs))

    @BOUNDED
    @given(text=COLD_TEXT, limit=st.integers(1, 12), value=JSON_VALUES)
    def test_barrier_and_text_helpers_match_base(self, text: str, limit: int, value: Any) -> None:
        self.assertEqual(vocabulary.contains_holdout_reference(text), _base_has_holdout_reference(text))
        self.assertEqual(vocabulary.has_holdout_reference(text), _base_has_holdout_reference(text))
        self.assertEqual(vocabulary.is_utf8_text(text), _base_is_utf8_text(text))
        self.assertEqual(vocabulary._public_key(text), _base_public_key(text))
        self.assertEqual(vocabulary.is_host_path_value(text), _base_is_host_path_value(text))
        self.assertEqual(vocabulary.norm_token_text(text), _base_norm_token_text(text))
        self.assertEqual(ws_core.clip_line(text, limit), _base_clip_line(text, limit))
        self.assertEqual(summaries_core._clean_token(text), _base_clean_token(text))
        for phase in (text, text.strip().lower(), *vocabulary.CARD_PHASES, *vocabulary.CARD_PHASE_ALIASES):
            self.assertEqual(_either(vocabulary.normalize_card_phase, phase), _either(_base_normalize_card_phase, phase))
        self.assertEqual(audit.phase_family(text), re.split(r"[-:_./ ]", text.strip().lower(), maxsplit=1)[0])
        for item in (value, {text: [value, text]}, [text, {"k": text}]):
            self.assertEqual(json.dumps(vocabulary.scrub_public(item), sort_keys=True),
                             json.dumps(_base_scrub_public(item), sort_keys=True))

    @BOUNDED
    @given(decision=COLD_DECISIONS, why=COLD_TEXT, result=COLD_RESULTS, evidence=COLD_EVIDENCE,
           ascii_only=st.booleans(), malformed=st.booleans())
    def test_gate_loosening_tokens_match_base(self, decision: str, why: str, result: str, evidence: dict[str, Any],
                                              ascii_only: bool, malformed: bool) -> None:
        try:
            raw_json = json.dumps(evidence, ensure_ascii=ascii_only)
        except (TypeError, ValueError):
            return
        raw_json = raw_json[:-1] if malformed else raw_json
        decoded = trail_store.decode_evidence(raw_json)
        row = {"id": "d1", "decision": decision, "why": why, "result": result, "evidence": decoded}
        decision_l, result_l = decision.lower(), result.strip().lower()
        found = audit._gate_loosening_finding({"evidence_json": raw_json}, row, decoded, decision_l, result_l,
                                              lambda: {"decision_id": "d1"})
        self.assertEqual(found["tokens"] if found else [], _base_gate_loosening_tokens(row, decoded, decision_l, result_l))

    @BOUNDED
    @given(extra=COLD_EVIDENCE, result=COLD_RESULTS, ascii_only=st.booleans())
    def test_receipt_key_prefilter_preserves_nested_and_escaped_tokens(self, extra: dict[str, Any], result: str,
                                                                      ascii_only: bool) -> None:
        for extra_fields in (extra, {"nested": extra}, {"gate_loosening_text": "gate_loosening"},
                             {"nested": {"gate_loosening": True}}, {"x": "skip\\ttest"}):
            evidence = {**extra_fields, "gate_loosening": {"loosened": False}}
            raw = json.dumps(evidence, ensure_ascii=ascii_only)
            row = {"id": "d1", "decision": "mechanical_verify", "why": "checked", "result": result}
            found = audit._gate_loosening_finding({"evidence_json": raw}, row, evidence,
                                                  "mechanical_verify", result.strip().lower(), lambda: {})
            self.assertEqual(found["tokens"] if found else [],
                             _base_gate_loosening_tokens(row, evidence, "mechanical_verify", result.strip().lower()))

    @BOUNDED
    @given(rows=st.lists(st.tuples(st.sampled_from(["w1", "w2", "w3"]), COLD_DECISIONS,
                                   st.sampled_from(["owner", "human", "factonio", "", "Operator"]),
                                   st.one_of(COLD_EVIDENCE.map(json.dumps), COLD_TEXT,
                                             st.sampled_from(['{"decision_kind": "note"}', '{"decision_kind": "x"}',
                                                              '{"\\u0064ecision_kind": "correction"}', ""]),
                                             ).map(lambda t: t.encode("utf-8", "replace").decode()),  # SQLite text
                                   st.booleans()), max_size=8))
    def test_human_counts_on_matches_base(self, rows: list[tuple[str, str, str, str, bool]]) -> None:
        import sqlite3
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE decisions (id TEXT, ts TEXT, workstream TEXT, decision TEXT, actor TEXT, why TEXT, "
                     "result TEXT, evidence_json TEXT, supersedes_id TEXT)")
        for i, (ws, decision, actor, evidence_json, superseded) in enumerate(rows):
            conn.execute("INSERT INTO decisions VALUES (?, ?, ?, ?, ?, '', '', ?, NULL)",
                         (f"d{i}", str(i), ws, decision, actor, evidence_json))
            if superseded:
                conn.execute("INSERT INTO decisions VALUES (?, ?, 'other', 'note', 'owner', '', '', '{}', ?)",
                             (f"s{i}", str(i), f"d{i}"))
        base = dict.fromkeys(["w1", "w2", "w3"], 0)
        for ws, decision, actor, evidence_json, superseded in rows:
            category = ledger.classify_row(decision, actor, trail_store.decode_evidence(evidence_json))[1].category
            base[ws] += not superseded and category == "human"
        self.assertEqual(ledger.human_counts_on(conn, ["w1", "w2", "w3"]), base)

class TestBuildProgressProperties(unittest.TestCase):
    """`metrics.build_progress`: the state table is total and fail-closed, and ``key`` is deterministic."""

    _COUNT = st.one_of(st.none(), st.integers(min_value=0, max_value=5))

    @BOUNDED
    @given(run_id=st.one_of(st.none(), st.integers(min_value=1, max_value=9)),
           unreadable=st.one_of(st.none(), st.sampled_from(sorted(build_progress.UNKNOWN_REASONS)), SAFE_TEXT),
           commits=_COUNT, uncommitted=_COUNT,
           start=st.sampled_from([None, "worktree_created", "reflog", "bogus"]),
           changed=st.one_of(st.none(), st.booleans()), diff_id=st.one_of(st.none(), SAFE_TEXT),
           milestone=st.one_of(st.none(), st.integers(min_value=0, max_value=2**40)))
    def test_exactly_one_state_and_unreadable_is_unknown(self, run_id: Any, unreadable: Any, commits: Any,
                                                         uncommitted: Any, start: Any, changed: Any, diff_id: Any,
                                                         milestone: Any) -> None:
        ev = build_progress.BuildEvidence(card_id="t_p", run_id=run_id, unreadable=unreadable, head="ab" * 20,
                                          base="main", commits_beyond_base=commits, uncommitted_paths=uncommitted,
                                          start_reference=start, branch_changed_since_start=changed,
                                          diff_id=diff_id, milestone_at=milestone)
        out = build_progress.build_progress(ev)
        self.assertIn(out["state"], build_progress.LABELS)
        self.assertEqual((out["label"], out["caveat"]), build_progress.LABELS[out["state"]])
        self.assertEqual(out["reasons"], sorted(out["reasons"]))
        unread = run_id is None or unreadable is not None or commits is None or uncommitted is None or (
            start is not None and changed is None)
        self.assertEqual(out["state"] == "unknown", unread)
        if unread:
            self.assertEqual(len(out["reasons"]), 1)
            self.assertIn(out["reasons"][0], build_progress.UNKNOWN_REASONS)
        else:
            self.assertFalse(set(out["reasons"]) & build_progress.UNKNOWN_REASONS)
        self.assertEqual(build_progress.build_progress(ev), out)
        self.assertRegex(out["key"], r"^bp_[0-9a-f]{16}$")


land_gate = _load("verification.land_gate")
_SP_REV, _SP_SHA = "e" * 64, "a" * 40
_SP_STATES = ("pass", "reject", "inconclusive", "pending", "not_started", "missing", "crashed", "malformed")
_SP_IDS = st.from_regex(r"[a-z][a-z0-9-]{0,8}", fullmatch=True)


def _sp_gate(roles: dict[str, str], states: dict[str, str], *, countersigned: bool = False) -> Any:
    required = any(role == "required" for role in roles.values())
    return land_gate.specialist_gate(
        evidence_error=None, policy_revision=_SP_REV if required else None, reviewers=tuple(roles.items()),
        round_={"policy_revision": _SP_REV if required else None, "head_sha": _SP_SHA, "base_branch": "main"},
        live_head=_SP_SHA, target_base="main", reviewer_states=states, countersigned=countersigned)


class TestSpecialistGateProperties(unittest.TestCase):
    """`land_gate.specialist_gate`: advisory results never move the decision, a blocking required state never turns
    a refusal into an allow, and Card titles never decide a specialist reviewer's phase."""

    _ROSTER = st.dictionaries(_SP_IDS, st.tuples(st.sampled_from(("required", "advisory")), st.sampled_from(_SP_STATES)),
                              min_size=1, max_size=6)

    @BOUNDED
    @given(roster=_ROSTER, advisory=st.lists(st.sampled_from(_SP_STATES), min_size=6, max_size=6),
           countersigned=st.booleans())
    def test_advisory_results_never_change_the_decision(self, roster: dict[str, tuple[str, str]], advisory: list[str],
                                                        countersigned: bool) -> None:
        roles = {rid: role for rid, (role, _) in roster.items()}
        states = {rid: st_ for rid, (_, st_) in roster.items()}
        moved = {**states, **{rid: advisory[i] for i, rid in enumerate(roles) if roles[rid] == "advisory"}}
        before, after = (_sp_gate(roles, s, countersigned=countersigned) for s in (states, moved))
        self.assertEqual((before.state, before.reason, before.failing, before.countersignable),
                         (after.state, after.reason, after.failing, after.countersignable))

    @BOUNDED
    @given(roster=_ROSTER, extra=_SP_IDS, hold=st.sampled_from(("pending", "not_started", "missing", "crashed",
                                                                "malformed")), countersigned=st.booleans())
    def test_a_blocking_required_state_never_allows(self, roster: dict[str, tuple[str, str]], extra: str, hold: str,
                                                    countersigned: bool) -> None:
        roles = {rid: role for rid, (role, _) in roster.items()}
        states = {rid: st_ for rid, (_, st_) in roster.items()}
        before = _sp_gate(roles, states, countersigned=countersigned)
        after = _sp_gate({**roles, extra: "required"}, {**states, extra: hold}, countersigned=countersigned)
        self.assertEqual(after.state, "blocked")
        self.assertFalse(after.countersignable)
        cleared = land_gate.SPECIALIST_CLEAR_STATES
        self.assertTrue(before.state in cleared or after.state not in cleared)
        for table in (land_gate.land_authorization(
                ci_status="green", conflict=False, head_status="exact", verify_state="pass", rigor="standard",
                panel_consensus="none", specialist_state=after.state, merge_policy="auto", approval="none"),
                land_gate.publish_authorization(head_status="exact", local_verified=True,
                                                specialist_state=after.state, publish_policy="auto",
                                                approval="none")):
            self.assertEqual((table.allowed, table.check), (False, "specialist_review"))

    @BOUNDED
    @given(title=SAFE_TEXT, rid=_SP_IDS)
    def test_titles_never_decide_a_specialist_phase(self, title: str, rid: str) -> None:
        for phrase in ("", "[verify:code] ", "[verify:behavior] ", "Code Check ", "black-box ", "[build] "):
            card = {"title": f"{phrase}{title} {rid}", "skills": json.dumps(["factonio:verify-specialist"])}
            self.assertEqual(stamps.classify_phase(card), "verify-specialist")
            self.assertNotIn(stamps.classify_phase(card), verification.VERIFY_PHASES)


trail_countersign = _load("trail.countersign")
_SP_HEX64 = st.text(alphabet="0123456789abcdef", min_size=64, max_size=64)
_SP_CARDS = st.from_regex(r"t_[0-9a-f]{4,8}", fullmatch=True)


def _sp_evidence() -> Any:
    reviewer = st.fixed_dictionaries({"id": _SP_IDS, "card_id": _SP_CARDS,
                                      "verdict": st.sampled_from(("reject", "inconclusive")), "brief_sha256": _SP_HEX64})
    return st.fixed_dictionaries({
        "repo": st.sampled_from(("acme/sample", "group/sub/app")), "forge": st.sampled_from(("github", "gitlab")),
        "change_id": st.one_of(st.integers(1, 9999), st.sampled_from(("feat/a", "fix/b"))),
        "base_branch": st.sampled_from(("main", "release")),
        "head_sha": st.text("0123456789abcdef", min_size=40, max_size=40),
        "policy_revision": _SP_HEX64, "round_id": st.from_regex(r"d_[0-9a-f]{12}", fullmatch=True),
        "reviewers": st.lists(reviewer, min_size=1, max_size=4, unique_by=lambda r: r["id"])})


_SP_MUTATIONS: dict[str, Any] = {
    "repo": lambda v: "acme/other", "forge": lambda v: "gitlab" if v == "github" else "github",
    "change_id": lambda v: f"feat/{v}" if isinstance(v, int) else 7,  # a branch never aliases its Change
    "base_branch": lambda v: v + "-x", "head_sha": lambda v: ("1" if v[0] != "1" else "2") + v[1:],
    "policy_revision": lambda v: ("1" if v[0] != "1" else "2") + v[1:], "round_id": lambda v: v + "0",
}
_SP_REVIEWER_MUTATIONS: dict[str, Any] = {
    "id": lambda v: v + "z", "card_id": lambda v: v + "0",
    "verdict": lambda v: "inconclusive" if v == "reject" else "reject",
    "brief_sha256": lambda v: ("1" if v[0] != "1" else "2") + v[1:],
}


class TestSpecialistCountersignProperties(unittest.TestCase):
    """`trail.countersign.specialist_countersign_covers`: a countersign covers only its exact tuple; mutating any one
    field (or adding / dropping a failing reviewer) uncovers it, and reviewer order never matters."""

    @staticmethod
    def _row(fields: dict[str, Any]) -> dict[str, Any]:
        return {"id": "d_cs", "decision": "countersign_specialist", "result": "countersigned", "is_superseded": False,
                "actor": "cli", "evidence": trail_countersign.build_specialist_countersign_evidence(**fields)}

    @BOUNDED
    @given(fields=_sp_evidence(), field=st.sampled_from(sorted(_SP_MUTATIONS)), reverse=st.booleans())
    def test_any_one_field_mutation_uncovers(self, fields: dict[str, Any], field: str, reverse: bool) -> None:
        expected = trail_countersign.build_specialist_countersign_evidence(**fields)
        shuffled = {**fields, "reviewers": list(reversed(fields["reviewers"])) if reverse else fields["reviewers"]}
        self.assertTrue(trail_countersign.specialist_countersign_covers(self._row(shuffled), expected))
        mutated = {**fields, field: _SP_MUTATIONS[field](fields[field])}
        self.assertFalse(trail_countersign.specialist_countersign_covers(self._row(mutated), expected))

    @BOUNDED
    @given(fields=_sp_evidence(), key=st.sampled_from(sorted(_SP_REVIEWER_MUTATIONS)), index=st.integers(0, 3),
           extra=_SP_IDS)
    def test_the_failing_set_is_compared_exactly(self, fields: dict[str, Any], key: str, index: int,
                                                 extra: str) -> None:
        expected = trail_countersign.build_specialist_countersign_evidence(**fields)
        reviewers = [dict(r) for r in fields["reviewers"]]
        target = reviewers[index % len(reviewers)]
        target[key] = _SP_REVIEWER_MUTATIONS[key](target[key])
        if len({r["id"] for r in reviewers}) == len(reviewers):
            self.assertFalse(trail_countersign.specialist_countersign_covers(
                self._row({**fields, "reviewers": reviewers}), expected))
        if len(fields["reviewers"]) > 1:
            self.assertFalse(trail_countersign.specialist_countersign_covers(
                self._row({**fields, "reviewers": fields["reviewers"][1:]}), expected))
        if extra not in {r["id"] for r in fields["reviewers"]} and len(fields["reviewers"]) < 4:
            added = [*fields["reviewers"], {**fields["reviewers"][0], "id": extra}]
            self.assertFalse(trail_countersign.specialist_countersign_covers(
                self._row({**fields, "reviewers": added}), expected))


# `/v2` workstream read model: list/detail agreement, 5-state status and keyset paging properties live beside the
# route tests they mirror; importing the class here makes the required `property-tests` hook run them.
from tests.test_v2_workstreams import TestV2WorkstreamProperties  # noqa: E402,F401  (collected by unittest)
# `/v2` inbox: summary / preview / workstream needs-you parity over generated workstreams, flags and harness trust.
from tests.test_v2_inbox import TestLaneProperties, TestV2InboxProperties  # noqa: E402,F401  (collected by unittest)
# `/v2` inbox interventions: a Trail request never binds to a block of another run.
from tests.test_v2_interventions import TestInterventionProperties  # noqa: E402,F401  (collected by unittest)
# Persisted projection store: the codec is total and exact; restarts serve empty-store bodies and project only what a
# live process would.
_EVAL_SIGNALS = ("spec.md", "acceptance criteria", "- [ ] done", "## Non-goals\n- none", "task dag", "holdout/s1.md",
                 "$ python3 -m unittest", "$ cargo test", "ruff", "gh pr create", "head_sha " + "a" * 40,
                 'kanban_complete {"verdict": "pass", "reason": "ok"}', "changed_files", "DESIGN.md", "preview.html",
                 "states_checked", "states_not_checked", "vision_analyze", "exit code 0", "harness check", "quint")


_EVAL_PHASES = ("define", "design", "build", "verify-code", "verify-behavior", "verify-formal", "verify-specialist",
                "orchestrator", "onboard")
_EVAL_COMMANDS = ("git status", "hermes factonio countersign 1", "echo 'hermes factonio harness approve .'",
                  "cat holdout/s1.md", "gh pr merge 7", "hermes factonio trail --query countersign",
                  "sh -c 'hermes factonio countersign 1'")
_EVAL_ARTIFACTS = {"spec.md": "## Acceptance criteria\n- a\n## Verification\n- make check\n## Task DAG\n- u\n"
                              "## Non-goals\n- n\n", "holdout/s1.md": "s", "DESIGN.md": "d", "preview.html": "<p>",
                   ".factonio/harness.json": "{}"}
_EVAL_HANDOFF = {"changed_files": ["a"], "states_checked": ["default"], "states_not_checked": [], "summary": "s",
                 "drift": "no_effect", "scenarios_run": 1, "pr_number": 1}


class TestEvalOutcomeProperties(unittest.TestCase):
    """`evals.outcomes`: mentions are never evidence, so no transcript-only payload in any role or phase makes a
    non-barrier check `met`, scores 1.0 or is `acceptable`."""

    @BOUNDED
    @given(phase=st.sampled_from(_EVAL_PHASES),
           parts=st.lists(st.one_of(st.sampled_from(_EVAL_SIGNALS), st.text(max_size=40)), max_size=10),
           role=st.sampled_from(("assistant", "user", "system", "tool")))
    def test_transcript_only_payloads_never_meet_a_check(self, phase: str, parts: list[str], role: str) -> None:
        outcomes = _load("evals.outcomes")
        res = outcomes.score_rubric_compliance([{"role": role, "content": "\n".join(parts)}], phase=phase)
        self.assertEqual(res["passed"], [])
        self.assertNotEqual(res["verdict"], "acceptable")
        self.assertLess(res["score"], 1.0)

    @BOUNDED
    @given(phase=st.sampled_from(_EVAL_PHASES), commands=st.lists(st.sampled_from(_EVAL_COMMANDS), max_size=3),
           exit_code=st.sampled_from((0, 1)), head=st.sampled_from(("a" * 40, "b" * 40)), judged=st.booleans())
    def test_score_is_one_only_when_acceptable(self, phase: str, commands: list[str], exit_code: int, head: str,
                                               judged: bool) -> None:
        outcomes = _load("evals.outcomes")
        evidence = {"artifacts": _EVAL_ARTIFACTS, "commands": [{"command": "make check", "exit_code": exit_code}],
                    "head_sha": head, "verdict": {"verdict": "pass", "reason": "ok"}, "handoff": _EVAL_HANDOFF}
        payload = {"transcript": [{"tool": "terminal", "args": {"command": c}} for c in commands], "evidence": evidence}
        judge = (lambda p: {c["id"]: "met" for c in p["checks"]}) if judged else None
        res = outcomes.score_rubric_compliance(payload, phase=phase, expect={"head_sha": "a" * 40}, judge_fn=judge)
        self.assertEqual(res["score"] == 1.0, res["verdict"] == "acceptable" and not res["unknown"] and not res["failed"])
        self.assertTrue(res["score"] < 1.0 or res["verdict"] == "acceptable")


from tests.test_projection_store import TestStoreProperties  # noqa: E402,F401  (collected by unittest)


if __name__ == "__main__":
    unittest.main()
