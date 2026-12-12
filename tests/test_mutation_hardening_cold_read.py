"""Mutation hardening for the cold sidebar read's exact fast paths (`vocabulary`, `panel_parts.refs` /
`panel_parts.stamps`, `summaries.core`): each case pins an input a fast-path mutant would decide differently from the
general path it short-circuits. Re-exported by the `mutation-core` modules that own those files.
"""

from __future__ import annotations

import itertools
import math
import re
import sys
import unittest
from types import MappingProxyType

from tests._env import PLUGIN_ROOT

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.foundation import vocabulary
from factonio.summaries import core as summaries_core
from factonio.verification.panel_parts import refs, stamps


class TestColdReadFastPathHardening(unittest.TestCase):
    def test_host_path_markers_without_separators_are_host_paths(self):
        for marker in ("HERMES_HOME", "plugin-data", "x.hermes", "Plugin-Data"):
            self.assertTrue(vocabulary.is_host_path_value(marker), marker)
        for plain in ("hermes", "plugin", "data", "factonio:build", ""):
            self.assertFalse(vocabulary.is_host_path_value(plain), plain)

    def test_scrub_public_redacts_inside_tuples_and_lists(self):
        for container in (tuple, list):
            self.assertEqual(vocabulary.scrub_public(container(["holdout/s1.md", "ok", 1])),
                             [vocabulary.HOLDOUT_REDACTED, "ok", 1])

    def test_scrub_public_every_type_branch(self):
        class Text(str):
            pass

        class Items(list):  # a list subclass that is not exactly `list`
            pass

        red, ok_text = vocabulary.HOLDOUT_REDACTED, Text("ok")
        cases = [
            ("ok", "ok"), ("holdout/a", red), ("é ok", "é ok"), ("tab\tok", "tab\tok"), ("ho\x1b[31mldout", red),
            ("bad\ud800", "bad?"), (ok_text, ok_text), (Text("holdout/a"), red), (7, 7), (True, True), (None, None),
            (1.5, 1.5), (math.inf, None), (-math.inf, None), (math.nan, None), (b"holdout", b"holdout"),
            (MappingProxyType({"holdout_path": 1, "k": "holdout/x", "\ud800": 2, "n": 3}), {"k": red, "n": 3}),
            ({"holdout": 1, 2: ["holdout/b", "ok"]}, {2: [red, "ok"]}), (Items(["holdout/c", 1]), [red, 1]),
            (("ok", "holdout/d"), ["ok", red]), ((), []), ({}, {}),
        ]
        for value, want in cases:
            got = vocabulary.scrub_public(value)
            self.assertEqual((type(got), got), (type(want), want), repr(value))

    def test_heading_cut_matches_multiline_regex_on_every_small_hash_text(self):
        heading = re.compile(r"^[ \t]*##(?:[ \t]|$)", re.MULTILINE)
        for size in range(8):
            for chars in itertools.product("#\n x\t", repeat=size):
                text = "".join(chars)
                want = next((m.start() for m in heading.finditer(text) if m.start() > 0), len(text))
                self.assertEqual(stamps._first_heading_after_start(text), want, repr(text))

    def test_heading_cut_scans_hash_heavy_lines_linearly(self):
        class Counted(str):
            """Counts the characters each `find` / `rfind` examines."""
            work = 0

            def find(self, sub, start=0, end=None):  # type: ignore[override]
                end = len(self) if end is None else end
                i = str.find(self, sub, start, end)
                Counted.work += (end if i == -1 else i + len(sub)) - start
                return i

            def rfind(self, sub, start=0, end=None):  # type: ignore[override]
                end = len(self) if end is None else end
                i = str.rfind(self, sub, start, end)
                Counted.work += end - (start if i == -1 else i)
                return i

        for body in ("x" + "##" * 4000, "a\nx" + "##" * 4000, ("x" + "##" * 200 + "\n") * 40,
                     "a\n" + " " * 4000 + "x##", "a\n" + "b\n" * 4000 + "## Cut\n- c"):
            Counted.work = 0
            text = Counted(body)
            want = next((m.start() for m in re.finditer(r"^[ \t]*##(?:[ \t]|$)", body, re.MULTILINE)
                         if m.start() > 0), len(body))
            self.assertEqual(stamps._first_heading_after_start(text), want)
            self.assertLessEqual(Counted.work, 3 * len(body) + 3, (body[:12], Counted.work))
            self.assertEqual(stamps.card_header_block(body), body[:want])

    def test_pr_ref_prefilters_keep_url_and_short_references(self):
        def ref(text: str) -> object:
            return refs.pr_ref_from_text({"title": "", "body": text, "result": ""})

        self.assertEqual((ref("see https://github.com/o/r/pull/7") or {}).get("number"), 7)
        self.assertEqual((ref("https://gl.example/g/r/-/merge_requests/3") or {}).get("number"), 3)
        self.assertEqual((ref("fixes o/r#12") or {}).get("number"), 12)
        for text in ("https://github.com/o/r", "/pull/7", "https://x/-/issues/3", "o/r#0", "#5", ""):
            self.assertIsNone(ref(text), text)

    def test_single_string_json_list_fast_path_keeps_escapes_and_quotes_exact(self):
        self.assertEqual(stamps.parse_json_list('["factonio:build"]'), ["factonio:build"])
        self.assertEqual(stamps.parse_json_list('["a\\"b"]'), ['a"b'])
        self.assertEqual(stamps.parse_json_list('["x", "y"]'), ["x", "y"])
        self.assertEqual(stamps.parse_json_list('["\\u0041"]'), ["A"])
        self.assertEqual(stamps.parse_json_list('[""]'), [""])

    def test_clean_token_ascii_fast_path(self):
        self.assertEqual(summaries_core._clean_token(" abc "), "abc")
        for bad in ("a b", "", "   ", "a\tb", "a\x7fb"):
            self.assertIsNone(summaries_core._clean_token(bad), repr(bad))
