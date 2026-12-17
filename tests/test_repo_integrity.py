"""In-process tests for tools/check_repo_integrity.py manifest, skill-frontmatter, ARCHITECTURE.md, entrypoint and
generated-API-type and watermark checks, and for tools/generate_arch_map.py, tools/generate_api_types.py and
tools/generate_watermark.py on temp fixtures."""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parent.parent

sys.path.insert(0, str(PLUGIN_ROOT / "tools"))
try:
    import check_repo_integrity as integrity
    import generate_api_types as apitypes
    import generate_arch_map as archmap
    import generate_watermark as watermark
finally:
    sys.path.pop(0)

VALID_MANIFEST = (
    "name: factonio\nlabel: Factonio\nversion: 1.0.0\nmanifest_version: 1\n"
    "description: d\nlicense: MIT\nprovides_tools:\n  - factonio_start\n"
)


class _TmpRepo(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        patcher = mock.patch.object(integrity, "REPO_ROOT", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, rel: str, text: str) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path


class TestCheckPluginManifest(_TmpRepo):
    def run_check(self) -> list[str]:
        errors: list[str] = []
        integrity.check_plugin_manifest(errors)
        return errors

    def test_valid_manifest_passes(self) -> None:
        self.write("plugin.yaml", VALID_MANIFEST)
        self.assertEqual(self.run_check(), [])

    def test_missing_manifest_is_reported(self) -> None:
        self.assertEqual(self.run_check(), ["Missing plugin.yaml"])

    def test_non_mapping_manifest_is_rejected(self) -> None:
        for text in ("- a\n- b\n", "just a string\n", ""):
            with self.subTest(text=text):
                self.write("plugin.yaml", text)
                self.assertEqual(self.run_check(), ["plugin.yaml did not parse as a YAML mapping"])

    def test_missing_and_empty_required_fields_are_each_reported(self) -> None:
        self.write("plugin.yaml", "name: factonio\nlabel: ''\nprovides_tools: []\n")
        errors = self.run_check()
        for key in ("label", "version", "manifest_version", "description", "license", "provides_tools"):
            self.assertIn(f"plugin.yaml missing required field: {key}", errors)
        self.assertNotIn("plugin.yaml missing required field: name", errors)
        self.assertEqual(len(errors), 6)

    def test_wrong_name_is_rejected(self) -> None:
        self.write("plugin.yaml", VALID_MANIFEST.replace("name: factonio", "name: other"))
        self.assertEqual(self.run_check(), ["plugin.yaml name must be 'factonio', got 'other'"])

    def test_missing_name_reports_field_and_mismatch(self) -> None:
        self.write("plugin.yaml", VALID_MANIFEST.replace("name: factonio\n", ""))
        self.assertEqual(self.run_check(), [
            "plugin.yaml missing required field: name",
            "plugin.yaml name must be 'factonio', got None",
        ])


class TestCheckHookParity(_TmpRepo):
    def run_check(self, hooks_yaml: str, init_src: str) -> list[str]:
        self.write("plugin.yaml", VALID_MANIFEST + hooks_yaml)
        self.write("src/factonio/__init__.py", init_src)
        errors: list[str] = []
        integrity.check_hook_parity(errors)
        return errors

    def test_exact_parity_passes(self) -> None:
        src = 'def register(ctx):\n    ctx.register_hook("a", f)\n    ctx.register_hook("b", g)\n'
        self.assertEqual(self.run_check("provides_hooks:\n  - b\n  - a\n", src), [])

    def test_mismatched_hooks_are_rejected(self) -> None:
        errors = self.run_check("provides_hooks:\n  - a\n  - c\n", 'ctx.register_hook("a", f)\nctx.register_hook("b", g)\n')
        self.assertEqual(errors, ["plugin.yaml provides_hooks ['a', 'c'] != hooks registered in __init__.py ['a', 'b']"])

    def test_duplicates_dynamic_names_and_bad_shapes_are_rejected(self) -> None:
        errors = self.run_check("provides_hooks:\n  - a\n  - a\n", 'ctx.register_hook("a", f)\nctx.register_hook(n, g)\n')
        self.assertIn("plugin.yaml provides_hooks has duplicates: ['a', 'a']", errors)
        self.assertIn("__init__.py registers a hook with a non-literal name; use a string literal", errors)
        for bad in ("", "provides_hooks: a\n", "provides_hooks:\n  - 1\n"):
            with self.subTest(bad=bad):
                self.assertEqual(self.run_check(bad, ""), ["plugin.yaml provides_hooks must be a list of hook names"])

    def test_missing_manifest_is_left_to_manifest_check(self) -> None:
        errors: list[str] = []
        integrity.check_hook_parity(errors)
        self.assertEqual(errors, [])

    def test_missing_package_init_fails_closed(self) -> None:
        self.write("plugin.yaml", VALID_MANIFEST + "provides_hooks:\n  - a\n")
        self.write("__init__.py", 'ctx.register_hook("a", f)\n')
        errors: list[str] = []
        integrity.check_hook_parity(errors)
        self.assertEqual(errors, ["src/factonio/__init__.py is missing; cannot check provides_hooks parity"])


class TestCheckDashboardManifest(_TmpRepo):
    def run_check(self, version: str) -> list[str]:
        self.write("plugin.yaml", VALID_MANIFEST)
        self.write("dashboard/manifest.json", '{"name": "factonio", "version": "%s"}' % version)
        self.write("dashboard/plugin_api.py", "")
        errors: list[str] = []
        integrity.check_dashboard_manifest(errors)
        return errors

    def test_version_must_match_plugin_yaml(self) -> None:
        self.assertEqual(self.run_check("1.0.0"), [])
        self.assertEqual(self.run_check("0.9.9"),
                         ["dashboard/manifest.json version '0.9.9' != plugin.yaml version '1.0.0'"])

    def test_live_release_versions_agree(self) -> None:
        import json

        dashboard = json.loads((PLUGIN_ROOT / "dashboard" / "manifest.json").read_text(encoding="utf-8"))
        plugin = integrity.safe_load((PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8"))
        self.assertEqual((plugin["version"], dashboard["version"]), ("0.5.2", "0.5.2"))


class TestCheckSkillFile(_TmpRepo):
    def run_check(self, text: str | None, expected: str = "build") -> list[str]:
        path = self.root / "skills" / "build" / "SKILL.md"
        if text is not None:
            self.write("skills/build/SKILL.md", text)
        errors: list[str] = []
        integrity._check_skill_file(path, expected, errors)
        return errors

    def test_valid_frontmatter_passes(self) -> None:
        self.assertEqual(self.run_check("---\nname: build\ndescription: Use when building.\n---\n# Body\n"), [])

    def test_missing_file_is_reported(self) -> None:
        self.assertEqual(self.run_check(None), ["Missing skill file: skills/build/SKILL.md"])

    def test_missing_and_unterminated_frontmatter_are_rejected(self) -> None:
        self.assertEqual(self.run_check("# no frontmatter\n"), ["skills/build/SKILL.md missing YAML frontmatter"])
        self.assertEqual(self.run_check("---\nname: build\n"), ["skills/build/SKILL.md has unterminated YAML frontmatter"])

    def test_non_mapping_frontmatter_is_rejected(self) -> None:
        self.assertEqual(self.run_check("---\n- name\n---\n"), ["skills/build/SKILL.md frontmatter is not a mapping"])

    def test_empty_frontmatter_reports_name_and_description(self) -> None:
        self.assertEqual(self.run_check("---\n---\n"), [
            "skills/build/SKILL.md frontmatter name=None != 'build'",
            "skills/build/SKILL.md frontmatter missing description",
        ])

    def test_name_mismatch_and_blank_description_are_rejected(self) -> None:
        self.assertEqual(self.run_check("---\nname: define\ndescription: '   '\n---\n"), [
            "skills/build/SKILL.md frontmatter name='define' != 'build'",
            "skills/build/SKILL.md frontmatter missing description",
        ])


class TestCheckMarkdownLinks(_TmpRepo):
    def test_threat_model_links_are_checked(self) -> None:
        self.write("SECURITY.md", "[model](docs/THREAT_MODEL.md)\n")
        self.write("docs/THREAT_MODEL.md", "[ok](../SECURITY.md) [gone](missing/file.py)\n")
        errors: list[str] = []
        integrity.check_markdown_links(errors)
        self.assertEqual(errors, ["Broken local link in docs/THREAT_MODEL.md: 'missing/file.py'"])

    def test_architecture_doc_links_are_checked_outside_code_fences(self) -> None:
        self.write("ports.py", "")
        self.write("docs/ARCHITECTURE.md", "[ok](../ports.py) [gone](trail/store.py)\n```bash\n[fenced](nope.py)\n```\n")
        errors: list[str] = []
        integrity.check_markdown_links(errors)
        self.assertEqual(errors, ["Broken local link in docs/ARCHITECTURE.md: 'trail/store.py'"])

    def run_check(self) -> list[str]:
        errors: list[str] = []
        integrity.check_markdown_links(errors)
        return errors

    def test_same_and_cross_file_anchors_resolve(self) -> None:
        self.write("README.md", "# Factonio\n## Quick start\n[g](docs/guide.md#a-heading) [s](#quick-start) [top](#)\n"
                                "[enc](docs/guide.md#caf%C3%A9-notes) [img](docs/a.png#frag) [blank]( )\n")
        self.write("docs/guide.md", "# Guide\n## A Heading\n### Café notes\n[back](../README.md#quick-start)\n")
        self.write("docs/a.png", "")
        self.assertEqual(self.run_check(), [])

    def test_missing_same_file_cross_file_and_case_mismatched_anchors_fail(self) -> None:
        self.write("README.md", "## Quick start\n[a](#missing) [b](docs/guide.md#missing) [c](#Quick-Start)\n"
                                '<a href="docs/guide.md#nope">x</a>\n')
        self.write("docs/guide.md", "# Guide\n```\n## Missing\n```\n")
        self.assertEqual(self.run_check(), [
            "Broken anchor in README.md: '#missing'",
            "Broken anchor in README.md: 'docs/guide.md#missing'",
            "Broken anchor in README.md: '#Quick-Start'",
            "Broken anchor in README.md: 'docs/guide.md#nope'",
        ])

    def test_links_escaping_the_repository_fail_even_when_the_target_exists(self) -> None:
        self.write("outside.md", "# Outside\n")
        self.write("other/outside.md", "# Outside\n")
        self.root = self.root / "other" / "repo"
        (self.root / "docs").mkdir(parents=True)
        os.symlink(self.root.parent.parent / "outside.md", self.root / "docs" / "link.md")
        self.write("docs/x.md", "[up](../../outside.md) [sym](link.md) [symanchor](link.md#outside)\n")
        with mock.patch.object(integrity, "REPO_ROOT", self.root):
            errors = self.run_check()
        self.assertTrue((self.root / "docs" / "../../outside.md").resolve().is_file())
        self.assertEqual(errors, [
            "Local link escapes the repository in docs/x.md: '../../outside.md'",
            "Local link escapes the repository in docs/x.md: 'link.md'",
            "Local link escapes the repository in docs/x.md: 'link.md#outside'",
        ])
        self.write("docs/x.md", "[gone](../../missing.md)\n")
        with mock.patch.object(integrity, "REPO_ROOT", self.root):
            self.assertEqual(self.run_check(), ["Local link escapes the repository in docs/x.md: '../../missing.md'"])

    def test_heading_anchors_follow_github_slug_rules(self) -> None:
        text = ("# CLI subcommands (`hermes factonio ...`)\n## Docked Right-Sidebar Tab & Settings\n"
                "## Dup\n## Dup\n## dup\n```bash\n# Fenced\n```\n~~~~\n# Tilde\n~~~\n# Still fenced\n~~~~\n"
                "### [Linked](x.md) text ##\n#NoSpace\n    # Indented code\n#### snake_case-ok\n")
        self.assertEqual(integrity.heading_anchors(text), {
            "cli-subcommands-hermes-factonio-", "docked-right-sidebar-tab--settings", "dup", "dup-1", "dup-2",
            "linked-text", "snake_case-ok",
        })
        self.assertEqual(integrity.heading_anchors("```\n# Unclosed\n"), set())

    def test_heading_anchors_reserve_emitted_suffixed_slugs(self) -> None:
        self.assertEqual(integrity.heading_anchors("# A\n# A-1\n# A\n"), {"a", "a-1", "a-2"})
        self.assertEqual(integrity.heading_anchors("# A\n# A\n# A-1\n"), {"a", "a-1", "a-1-1"})
        self.write("README.md", "# A\n# A-1\n# A\n[x](#a-2) [y](#a-3)\n")
        self.assertEqual(self.run_check(), ["Broken anchor in README.md: '#a-3'"])

    def test_heading_anchors_strip_underscore_emphasis_but_keep_code_and_identifiers(self) -> None:
        self.assertEqual(integrity.heading_anchors("## _Install_\n## __Bold__ and `_code_`\n## snake_case_name\n"),
                         {"install", "bold-and-_code_", "snake_case_name"})

    def test_escaped_underscores_stay_literal_in_heading_anchors(self) -> None:
        # GitHub renders `\_Install\_` as `_Install_`, `\\_Install\\_` as `\<em>Install\</em>`, `_a\_b_` as `<em>a_b</em>`.
        self.assertEqual(integrity.heading_anchors("## \\_Install\\_\n"), {"_install_"})
        self.assertEqual(integrity.heading_anchors("## \\\\_Install\\\\_\n## _a\\_b_\n"), {"install", "a_b"})
        self.assertEqual(integrity.heading_anchors("## `\\_x_` and \\*star\\*\n"), {"_x_-and-star"})
        self.write("README.md", "## \\_Install\\_\n[valid](#_install_) [bad](#install)\n")
        self.assertEqual(self.run_check(), ["Broken anchor in README.md: '#install'"])

    def test_underscore_emphasis_spans_inline_code(self) -> None:
        # GitHub renders `_Install `now`_` as `<em>Install <code>now</code></em>` and `_`a_b`_` as `<em><code>a_b</code></em>`.
        self.assertEqual(integrity.heading_anchors("## _Install `now`_\n"), {"install-now"})
        self.assertEqual(integrity.heading_anchors("## _`a_b`_\n"), {"a_b"})
        self.write("README.md", "## _Install `now`_\n[valid](#install-now) [bad](#_install-now_)\n")
        self.assertEqual(self.run_check(), ["Broken anchor in README.md: '#_install-now_'"])

    def test_n_backtick_code_spans_and_link_syntax_in_code_stay_literal(self) -> None:
        # GitHub: ``` ``_code_`` ``` -> <code>_code_</code>; `[label](target)` in code stays literal; ``` `` a `` ``` -> <code>a</code>.
        self.assertEqual(integrity.heading_anchors("## ``_code_``\n## ``a `b` c``\n## `[label](target)`\n"),
                         {"_code_", "a-b-c", "labeltarget"})
        self.assertEqual(integrity.heading_anchors("## `` a `` b\n## ``x` y\n## [CLI (`foo`)](docs/cli.md)\n"),
                         {"a-b", "x-y", "cli-foo"})
        self.write("README.md", "## ``_code_``\n## `[label](README.md)`\n"
                   "[ok](#_code_) [bad](#code) [ok](#labelreadmemd) [bad](#label)\n")
        self.assertEqual(self.run_check(), ["Broken anchor in README.md: '#code'", "Broken anchor in README.md: '#label'"])

    def test_backtick_line_with_backticks_in_info_string_is_not_a_fence(self) -> None:
        self.write("README.md", "```literal```\n# Real\n[go](#real)\n")
        self.assertEqual(self.run_check(), [])

    def test_links_inside_longer_fences_with_nested_shorter_fences_are_skipped(self) -> None:
        self.write("README.md", "# Top\n````markdown\n```bash\nx\n```\n[example](#missing)\n````\n[ok](#top) [bad](#gone)\n")
        self.assertEqual(self.run_check(), ["Broken anchor in README.md: '#gone'"])


INVARIANTS = 'LAYER_ORDER: tuple[str, ...] = ("Foundation", "Config & Storage", "Adapters")\nMODULE_LAYERS = {}\n'
VALID_ARCH_DOC = "# Arch\nFoundation, Config & Storage and Adapters.\nRun `python3 tools/generate_arch_map.py`.\n"


class TestCheckArchitectureDoc(_TmpRepo):
    def run_check(self, doc: str | None = VALID_ARCH_DOC, invariants: str | None = INVARIANTS) -> list[str]:
        if doc is not None:
            self.write("docs/ARCHITECTURE.md", doc)
        if invariants is not None:
            self.write("tests/test_architecture_invariants.py", invariants)
        errors: list[str] = []
        integrity.check_architecture_doc(errors)
        return errors

    def test_valid_parity_passes(self) -> None:
        self.assertEqual(self.run_check(), [])
        self.assertEqual(self.run_check(invariants='LAYER_ORDER = ["Adapters"]\n'), [])

    def test_missing_doc_is_reported_alone(self) -> None:
        self.assertEqual(self.run_check(doc=None, invariants=None), ["Missing docs/ARCHITECTURE.md"])

    def test_missing_or_malformed_invariants_fail_closed(self) -> None:
        unreadable = "Cannot read a non-empty string-literal LAYER_ORDER from tests/test_architecture_invariants.py"
        cases = {
            "missing": None, "syntax error": "LAYER_ORDER = (\n", "no binding": "MODULE_LAYERS = {}\n",
            "empty": "LAYER_ORDER = ()\n", "non-literal": "LAYER_ORDER = tuple(NAMES)\n",
            "non-string": 'LAYER_ORDER = ("Foundation", 1)\n', "blank name": 'LAYER_ORDER = ("Foundation", " ")\n',
            "bare annotation": "LAYER_ORDER: tuple[str, ...]\n", "nul byte": 'LAYER_ORDER = ("Foundation",)\0\n',
        }
        for label, invariants in cases.items():
            with self.subTest(label=label):
                self.assertEqual(self.run_check(invariants=invariants), [unreadable])

    def test_only_top_level_bindings_count_and_the_last_wins(self) -> None:
        nested = INVARIANTS + 'def f():\n    LAYER_ORDER = ("Nope",)\n\n\nif X:\n    LAYER_ORDER = ("Nope",)\n'
        self.assertEqual(self.run_check(invariants=nested), [])
        rebound = INVARIANTS + 'LAYER_ORDER = ("Pure Core",)\n'
        self.assertEqual(self.run_check(invariants=rebound), ["docs/ARCHITECTURE.md does not name layer 'Pure Core' from LAYER_ORDER"])

    def test_invariants_are_parsed_never_executed(self) -> None:
        marker = self.root / "executed"
        self.assertEqual(self.run_check(invariants=f"open({str(marker)!r}, 'w')\n{INVARIANTS}"), [])
        self.assertFalse(marker.exists())

    def test_each_missing_layer_and_tool_reference_is_reported(self) -> None:
        self.assertEqual(self.run_check(doc="# Arch\nFoundation only; see tools/generate_arch_map.py\n"), [
            "docs/ARCHITECTURE.md does not name layer 'Config & Storage' from LAYER_ORDER",
            "docs/ARCHITECTURE.md does not name layer 'Adapters' from LAYER_ORDER",
        ])
        self.assertEqual(self.run_check(doc=VALID_ARCH_DOC.replace("tools/generate_arch_map.py", "the map tool")),
                         ["docs/ARCHITECTURE.md does not reference tools/generate_arch_map.py"])


class TestCheckRetiredChangeNames(_TmpRepo):
    def run_check(self) -> list[str]:
        errors: list[str] = []
        integrity.check_retired_change_names(errors)
        return errors

    def test_every_retired_surface_is_caught_and_canonical_names_pass(self) -> None:
        for retired in ("`factonio_pr_gate(repo, 7)`", "factonio_merge_pr", "factonio_publish_pr", "factonio_restack_pr",
                        "factonio_close_pr", "hermes factonio merge-pr", "`pr-gate`", "close-pr <repo>",
                        "POST /publish-pr", "/merge-pr", "restack-pr", "hermes factonio restack <repo>",
                        "stack_parent_pr=<n>", "`stack_pr_numbers`", "parent_pr=...", "`publish_pr` row",
                        "`merge_pr`", "`pr_gate`", "`restack_pr`", "`close_pr`"):
            with self.subTest(retired=retired):
                self.assertEqual(len(integrity.retired_change_name_hits(retired)), 1, retired)
        for canonical in ("`factonio_change_gate`", "factonio_land_change", "hermes factonio land-change",
                          "POST /publish-change", "hermes factonio restack-change", "stack_parent_change_id",
                          "`stack_change_ids`", "parent_change_id", "`publish_change`", "[pr-gate-and-repos.md]",
                          "`pr_number`", "`published_pr`", "repos/pr_gate.py", "`inspect_pr_gate`"):
            with self.subTest(canonical=canonical):
                self.assertEqual(integrity.retired_change_name_hits(canonical), [], canonical)

    def test_skills_and_top_level_docs_are_scanned_with_line_numbers(self) -> None:
        self.write("skills/build/references/workflow-reference.md", "ok\nrun `factonio_pr_gate`\n")
        self.write("README.md", "POST /merge-pr\n")
        self.write(".github/pull_request_template.md", "hermes factonio publish-pr\n")
        self.write("docs/ARCHITECTURE.md", "# Arch\n`harness`, `merge-pr`\n")
        self.write("docs/notes.md", "factonio_merge_pr is out of scope\n")
        errors = self.run_check()
        self.assertEqual(len(errors), 5, errors)
        self.assertIn("docs/notes.md:1: factonio_merge_pr", "\n".join(errors))
        self.assertIn("docs/ARCHITECTURE.md:2: merge-pr", "\n".join(errors))
        self.assertIn("skills/build/references/workflow-reference.md:2: factonio_pr_gate", errors[0])
        self.assertIn("README.md:1: merge-pr", "\n".join(errors))
        self.assertIn(".github/pull_request_template.md:1: publish-pr", "\n".join(errors))

    def test_nested_docs_are_scanned_with_line_numbers(self) -> None:
        self.write("docs/a/b.md", "# Guide\n\nuse `close_pr` here\n")
        self.write("docs/clean.md", "`factonio_land_change`\n")
        errors = self.run_check()
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("Retired *_pr name in docs/a/b.md:3: `close_pr`", errors[0])

    def test_missing_docs_are_left_to_other_checks(self) -> None:
        self.assertEqual(self.run_check(), [])


class TestCheckTemplates(_TmpRepo):
    def run_check(self) -> list[str]:
        errors: list[str] = []
        integrity.check_templates(errors)
        return errors

    def test_every_starter_template_is_required_and_py_json_must_parse(self) -> None:
        for name in integrity.EXPECTED_TEMPLATES:
            self.write(f"{integrity.TEMPLATES_DIR}/{name}", "x = 1\n" if name.endswith(".py") else "{}\n")
        self.assertEqual(self.run_check(), [])
        formal = f"{integrity.TEMPLATES_DIR}/formal/factonio_starter"
        self.write(f"{formal}_trace.json", "{not json")
        self.write(f"{formal}_trace_emitter.py", "def (:\n")
        (self.root / f"{formal}_trace_emitter.rs").unlink()
        (self.root / f"{formal}.qnt").unlink()
        o11y = f"{integrity.TEMPLATES_DIR}/o11y/otlp_capture"
        self.write(f"{o11y}.py", "def (:\n")
        (self.root / f"{o11y}.go").unlink()
        errors = self.run_check()
        self.assertEqual(len(errors), 6, errors)
        self.assertIn(f"Missing template: {o11y}.go", errors)
        self.assertTrue(any(e.startswith(f"{o11y}.py does not parse:") for e in errors), errors)
        self.assertIn(f"Missing template: {formal}.qnt", errors)
        self.assertIn(f"Missing template: {formal}_trace_emitter.rs", errors)
        self.assertTrue(any(e.startswith(f"{formal}_trace.json does not parse:") for e in errors), errors)
        self.assertTrue(any(e.startswith(f"{formal}_trace_emitter.py does not parse:") for e in errors), errors)
        templates = PLUGIN_ROOT / integrity.TEMPLATES_DIR
        on_disk = sorted(p.relative_to(templates).as_posix() for p in templates.rglob("*")
                         if p.is_file() and "__pycache__" not in p.parts)
        self.assertEqual(sorted(integrity.EXPECTED_TEMPLATES), on_disk)


class TestMain(unittest.TestCase):
    def test_expected_skills_match_every_bundled_skill_dir(self) -> None:
        on_disk = sorted(p.parent.name for p in (PLUGIN_ROOT / "skills").glob("*/SKILL.md"))
        self.assertEqual(sorted(integrity.EXPECTED_SKILLS), on_disk)
        self.assertIn("onboard", integrity.EXPECTED_SKILLS)

    def run_main(self, root: Path) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(integrity, "REPO_ROOT", root), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = integrity.main()
        return code, out.getvalue(), err.getvalue()

    def test_real_repository_passes_with_exit_zero(self) -> None:
        code, out, err = self.run_main(PLUGIN_ROOT)
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(out.startswith("OK: plugin manifest, hook parity,"))

    def test_broken_repository_reports_every_error_with_exit_one(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err = self.run_main(Path(tmp).resolve())
        self.assertEqual((code, out), (1, ""))
        self.assertIn("ERROR: Missing plugin.yaml\n", err)
        self.assertIn("ERROR: Missing dashboard/manifest.json\n", err)
        self.assertIn("ERROR: Missing skill file: skills/build/SKILL.md\n", err)
        self.assertIn("ERROR: Missing skill file: skills/onboard/SKILL.md\n", err)
        self.assertIn("ERROR: Missing template: src/factonio/harness/templates/python_architecture_invariants.py\n", err)
        self.assertIn("ERROR: Missing docs/ARCHITECTURE.md\n", err)


WORDS_35 = " ".join(["word"] * 35)


class TestCheckRepoProse(_TmpRepo):
    """`prose_findings` (pure) and `check_repo_prose` (reads `PROSE_DOCS` under REPO_ROOT); the planted cases are the
    nine define-run fixtures. Each rule has its own firing case, so dropping a rule turns that case red."""

    RULE_CASES = (  # (name, markdown, rel, expected (line, rule) findings)
        ("em-dash", "# Title here\n\nA dash \u2014 here.\n", "", [(3, "em-dash")]),
        ("semicolon", "# T\n\nOne; two.\n", "", [(3, "semicolon")]),
        ("long-sentence 36 words", f"# T\n\n{WORDS_35} word.\n", "", [(3, "long-sentence")]),
        ("title-case", "# A Title Cased Heading\n", "", [(1, "title-case")]),
        ("entry separator exempt once", "- `x` \u2014 does \u2014 a thing; twice\n", "",
         [(1, "em-dash"), (1, "semicolon")]),
        ("README literal elsewhere", "## Stack Support Matrix\n\n- Linux or macOS; Windows only via WSL2, on the Linux "
         "filesystem. Native Windows is unsupported\n", "docs/pipeline.md", [(3, "semicolon")]),
        ("paragraph lines join, first line counts", f"# T\n\nIntro.\n{WORDS_35}\nword.\n", "", [(3, "long-sentence")]),
        ("unclosed fence then prose before it", "One; two.\n```\nA; b \u2014 c\n", "", [(1, "semicolon")]),
    )
    SILENT_CASES = (
        ("35 words pass", f"# T\n\n{WORDS_35}.\n", ""),
        ("code span, fence, table and entry", "# T\n\nUse `a; b \u2014 c` here.\n\n```\na; b \u2014 c\n```\n\n"
         "| a; b | c \u2014 d |\n|---|---|\n| e; f | g |\n\n- `x` \u2014 does a thing\n", ""),
        ("README literal in README.md", "## Stack Support Matrix\n\n- Linux or macOS; Windows only via WSL2, on the Linux "
         "filesystem. Native Windows is unsupported\n", "README.md"),
        ("HTML line", "<p>a; b \u2014 c</p>\n", ""),
        ("image, link target, URL, entity", "See ![a; b \u2014 c](x.png) and [docs](a;b.md) at https://x.test/a;b, "
         "Tom &amp; Jerry.\n", ""),
        ("tilde and longer fences", "~~~\na; b\n~~~\n\n````\n```\na; b\n```\n````\n", ""),
        ("abbreviation, code span and link word counts", " ".join(["w"] * 32) + " e.g. `a b c` [x](y.md)\n", ""),
        ("title-case exemptions", "# Setup: Quick start. Then the CLI and C4 for Factonio's Harness\n", ""),
    )

    def test_each_rule_fires_once_with_its_line(self) -> None:
        for name, text, rel, want in self.RULE_CASES:
            with self.subTest(name):
                self.assertEqual([f[:2] for f in integrity.prose_findings(text, rel)], want)

    def test_exempt_text_never_produces_a_finding(self) -> None:
        for name, text, rel in self.SILENT_CASES:
            with self.subTest(name):
                self.assertEqual(integrity.prose_findings(text, rel), [])

    def test_long_sentence_counts_words_after_abbreviations_and_excerpts_stay_short(self) -> None:
        text = " ".join(["w"] * 34) + " e.g. " + "x" * 200 + ".\n"
        (finding,) = integrity.prose_findings(text)
        self.assertEqual(finding[:2], (1, "long-sentence"))
        self.assertTrue(finding[2].endswith("... (36 words)"), finding)
        long_marks = integrity.prose_findings(f"x \u2014 {'y' * 200}; z\n# A B{'b' * 99}")
        self.assertEqual([f[1] for f in long_marks], ["em-dash", "semicolon", "title-case"])
        self.assertLessEqual(max(len(f[2]) for f in long_marks), 80)

    def test_constants_match_the_settled_rules(self) -> None:
        self.assertEqual(integrity.MAX_SENTENCE_WORDS, 35)
        self.assertEqual(integrity.PROSE_DOCS, ("README.md", "docs/pipeline.md", "docs/configuration.md",
                                                "docs/cli-and-tools.md", "docs/compatibility.md", "SECURITY.md",
                                                "docs/ARCHITECTURE.md", "docs/THREAT_MODEL.md",
                                                "docs/stack-support.md"))

    def test_check_reports_each_finding_and_each_missing_doc(self) -> None:
        for rel in integrity.PROSE_DOCS[1:]:
            self.write(rel, "# Fine heading\n\nShort text.\n")
        self.write("docs/pipeline.md", "# Fine\n\nOne; two \u2014 three.\n")
        errors: list[str] = []
        integrity.check_repo_prose(errors)
        self.assertEqual(errors, ["Missing prose-checked doc: README.md",
                                  "Prose rule em-dash in docs/pipeline.md:3: One; two \u2014 three.",
                                  "Prose rule semicolon in docs/pipeline.md:3: One; two \u2014 three."])

    def test_main_exits_one_with_an_error_line_per_finding(self) -> None:
        for rel in integrity.PROSE_DOCS:
            self.write(rel, "# Fine\n")
        self.write("SECURITY.md", "# A Title Cased Heading\n")
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = integrity.main()
        self.assertEqual(code, 1)
        self.assertIn("ERROR: Prose rule title-case in SECURITY.md:1: A Title Cased Heading\n", err.getvalue())
        self.assertNotIn("Missing prose-checked doc", err.getvalue())


API_TYPES_FILES = (*apitypes.SCHEMA_RELS, apitypes.GENERATOR_REL, apitypes.OUTPUT_REL)


class TestGeneratedApiTypes(_TmpRepo):
    """`generate_api_types.py` (needs Pydantic: these tests fail, never skip, without it) and the stdlib-only
    `check_generated_api_types` digest freshness check."""

    def setUp(self) -> None:
        super().setUp()
        for rel in API_TYPES_FILES:
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.root / rel).write_bytes((PLUGIN_ROOT / rel).read_bytes())
        self.out = self.root / apitypes.OUTPUT_REL

    def run_check(self) -> list[str]:
        errors: list[str] = []
        integrity.check_generated_api_types(errors)
        return errors

    def run_gen(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = apitypes.main(list(argv), self.root)
        return code, out.getvalue(), err.getvalue()

    def test_check_passes_on_the_repository(self) -> None:
        proc = subprocess.run([sys.executable, str(PLUGIN_ROOT / apitypes.GENERATOR_REL), "--check"],
                              cwd=PLUGIN_ROOT, capture_output=True, text=True, check=False)
        self.assertEqual((proc.returncode, proc.stderr), (0, ""), proc.stdout)

    def test_render_is_deterministic_and_matches_the_committed_file(self) -> None:
        first, second = apitypes.generate(PLUGIN_ROOT), apitypes.generate(PLUGIN_ROOT)
        self.assertEqual(first, second)
        self.assertEqual(first.encode("utf-8"), (PLUGIN_ROOT / apitypes.OUTPUT_REL).read_bytes())
        self.assertTrue(first.startswith(apitypes.HEADER) and first.endswith("export const API_VERSION = 1\n"))
        self.assertNotIn("\r", first)

    def test_type_mapping_and_unsupported_annotations_fail_closed(self) -> None:
        from typing import Any, Literal, Optional

        class Model:
            pass

        models = {Model: "Model"}
        cases = {str: "string", int: "number", float: "number", bool: "boolean", type(None): "null", Any: "unknown",
                 Optional[int]: "number | null", (int | float | None): "number | null", list[Model]: "Model[]",
                 list[str | None]: "(string | null)[]", dict[str, list[bool]]: "Record<string, boolean[]>",
                 Literal["a", 1, True, None]: '"a" | 1 | true | null'}
        for annotation, expected in cases.items():
            with self.subTest(annotation=annotation):
                self.assertEqual(apitypes.ts_type(annotation, models), expected)
        for bad in (set[int], tuple[int, str], dict[int, str], bytes, object, list, Literal[1.5], "str"):
            with self.subTest(bad=bad), self.assertRaises(TypeError):
                apitypes.ts_type(bad, models)
        with self.assertRaises(TypeError):
            apitypes.render_body([], True)

    def test_write_then_check_and_drift_exits_one_without_writing(self) -> None:
        self.out.unlink()
        self.assertEqual(self.run_gen("--check")[0], 1)
        self.assertFalse(self.out.exists())
        self.assertEqual(self.run_gen()[0], 0)
        self.assertEqual(self.out.read_bytes(), (PLUGIN_ROOT / apitypes.OUTPUT_REL).read_bytes())
        self.assertEqual(self.run_gen("--check")[0], 0)
        self.out.write_bytes(self.out.read_bytes() + b"// edit\n")
        drifted = self.out.read_bytes()
        code, _out, err = self.run_gen("--check")
        self.assertEqual(code, 1)
        self.assertIn("run python3 tools/generate_api_types.py", err)
        self.assertEqual(self.out.read_bytes(), drifted)

    def test_bad_args_or_missing_pydantic_exit_two_without_writing(self) -> None:
        self.out.unlink()
        for argv in (("--write",), ("--check", "--check"), ("x",)):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_gen(*argv)[0], 2)
        with mock.patch.dict(sys.modules, {"pydantic": None}):
            for argv in ((), ("--check",)):
                code, _out, err = self.run_gen(*argv)
                self.assertEqual(code, 2)
                self.assertIn("Pydantic is required", err)
        self.assertFalse(self.out.exists())

    def test_digest_check_passes_on_fresh_copy(self) -> None:
        self.assertEqual(self.run_check(), [])
        self.assertEqual(integrity.API_TYPES_INPUTS, (*apitypes.SCHEMA_RELS, apitypes.GENERATOR_REL))

    def test_digest_check_fails_on_missing_hand_edited_or_stale_file(self) -> None:
        original = self.out.read_bytes()
        mutations = {
            "cannot read": lambda: self.out.unlink(),
            "body-sha256": lambda: self.out.write_bytes(original.replace(b"ok: boolean", b"ok: string")),
            "inputs-sha256": lambda: (self.root / apitypes.SCHEMAS_REL).write_text(
                (PLUGIN_ROOT / apitypes.SCHEMAS_REL).read_text(encoding="utf-8") + "# changed\n", encoding="utf-8"),
            "malformed generated header": lambda: self.out.write_bytes(original.replace(b"inputs-sha256: ", b"inputs-sha256:")),
        }
        for reason, mutate in mutations.items():
            with self.subTest(reason=reason):
                mutate()
                errors = self.run_check()
                self.assertEqual(len(errors), 1, errors)
                self.assertTrue(errors[0].startswith(f"{apitypes.OUTPUT_REL} is stale ("), errors)
                self.assertIn(reason, errors[0])
                self.assertIn("run python3 tools/generate_api_types.py", errors[0])
                self.out.write_bytes(original)
                (self.root / apitypes.SCHEMAS_REL).write_bytes((PLUGIN_ROOT / apitypes.SCHEMAS_REL).read_bytes())
        history = self.root / apitypes.SCHEMA_RELS[1]  # the sibling `dashboard/schemas.py` runs is an input too
        history.write_bytes(history.read_bytes() + b"# changed\n")
        errors = self.run_check()
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("inputs-sha256 does not match", errors[0])
        history.write_bytes((PLUGIN_ROOT / apitypes.SCHEMA_RELS[1]).read_bytes())
        self.assertEqual(self.run_check(), [])
        (self.root / apitypes.GENERATOR_REL).unlink()
        self.assertIn("cannot read", self.run_check()[0])


class TestGeneratedWatermark(_TmpRepo):
    """`generate_watermark.py` (stdlib only) and the `check_generated_watermark` drift check."""

    def setUp(self) -> None:
        super().setUp()
        for rel in (watermark.SOURCE_REL, watermark.OUTPUT_REL):
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.root / rel).write_bytes((PLUGIN_ROOT / rel).read_bytes())
        self.out, self.svg = self.root / watermark.OUTPUT_REL, self.root / watermark.SOURCE_REL

    def run_check(self) -> list[str]:
        errors: list[str] = []
        integrity.check_generated_watermark(errors)
        return errors

    def run_gen(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = watermark.main(list(argv), self.root)
        return code, out.getvalue(), err.getvalue()

    def test_check_passes_on_the_repository(self) -> None:
        proc = subprocess.run([sys.executable, str(PLUGIN_ROOT / watermark.GENERATOR_REL), "--check"],
                              cwd=PLUGIN_ROOT, capture_output=True, text=True, check=False)
        self.assertEqual((proc.returncode, proc.stderr), (0, ""), proc.stdout)
        self.assertEqual(self.run_check(), [])

    def test_mask_is_a_256px_one_bit_png_with_a_transparent_background(self) -> None:
        text = watermark.render(PLUGIN_ROOT)
        self.assertEqual(text.encode("utf-8"), (PLUGIN_ROOT / watermark.OUTPUT_REL).read_bytes())
        self.assertTrue(text.startswith("// GENERATED by tools/generate_watermark.py"))
        uri = text.split("'")[1]
        self.assertTrue(uri.startswith("data:image/png;base64,"))
        png = base64.b64decode(uri.split(",", 1)[1], validate=True)
        chunks = dict(watermark._chunks(png))
        self.assertEqual(chunks[b"IHDR"], struct.pack(">IIBBBBB", 256, 256, 1, 3, 0, 0, 0))
        self.assertEqual((chunks[b"PLTE"], chunks[b"tRNS"]), (b"\x00\x00\x00\xff\xff\xff", b"\x00"))
        rows = zlib.decompress(chunks[b"IDAT"])
        set_px = sum(bin(b).count("1") for i, b in enumerate(rows) if i % 33)  # skip each row's filter byte
        self.assertTrue(0.03 < set_px / 256 ** 2 < 0.10, set_px)  # the sparse hand-and-orb art, not a solid block
        self.assertLess(len(uri), 2_400)

    def test_write_then_check_and_drift_exits_one_without_writing(self) -> None:
        self.out.unlink()
        self.assertEqual(self.run_gen("--check")[0], 1)
        self.assertEqual(len(self.run_check()), 1)
        self.assertFalse(self.out.exists())
        self.assertEqual(self.run_gen()[0], 0)
        self.assertEqual(self.out.read_bytes(), (PLUGIN_ROOT / watermark.OUTPUT_REL).read_bytes())
        self.out.write_bytes(self.out.read_bytes().replace(b"base64,", b"base64,A"))
        drifted = self.out.read_bytes()
        code, _out, err = self.run_gen("--check")
        self.assertEqual(code, 1)
        self.assertIn("run python3 tools/generate_watermark.py", err)
        self.assertEqual(self.out.read_bytes(), drifted)
        self.assertEqual(self.run_check(), [f"{watermark.OUTPUT_REL} is out of date with {watermark.SOURCE_REL}; "
                                            "run python3 tools/generate_watermark.py"])
        for argv in (("--write",), ("--check", "--check")):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_gen(*argv)[0], 2)

    def test_unusable_logo_fails_closed_without_writing(self) -> None:
        original, before = self.svg.read_bytes(), self.out.read_bytes()
        match = watermark.DATA_URI_RE.search(original)
        assert match is not None
        png = base64.b64decode(match.group(1))

        def rechunk(edit: dict[bytes, bytes]) -> bytes:
            return watermark.PNG_SIG + b"".join(
                struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
                for kind, body in ((k, edit.get(k, v)) for k, v in watermark._chunks(png)))

        ihdr = dict(watermark._chunks(png))[b"IHDR"]

        def embed(data: bytes) -> bytes:
            return b'<image href="data:image/png;base64,' + base64.b64encode(data) + b'"/>'

        cases = {  # the duplicate xlink:href/href embed is one source; distinct art or no 1-bit art fails closed
            "found 0": b"<svg/>",
            "found 2": original + embed(rechunk({b"PLTE": b"\x00\x00\x00\xff\xff\xff"})),
            "found 0 ": original.replace(match.group(1), base64.b64encode(rechunk({b"IHDR": ihdr[:8] + b"\x02" + ihdr[9:]}))),
            "image data has the wrong size": original.replace(match.group(1), base64.b64encode(
                rechunk({b"IDAT": zlib.compress(b"\x00" * 10)}))),
            "two-colour palette": original.replace(match.group(1), base64.b64encode(rechunk({b"PLTE": b"\x00" * 9}))),
        }
        self.assertEqual(watermark.render(self.root), before.decode("utf-8"))
        for reason, svg in cases.items():
            with self.subTest(reason=reason):
                self.svg.write_bytes(svg)
                code, _out, err = self.run_gen()
                self.assertEqual(code, 2)
                self.assertIn(reason.strip(), err)
                self.assertEqual(self.out.read_bytes(), before)
                self.assertIn(reason.strip(), self.run_check()[0])
        self.svg.unlink()
        self.assertIn("cannot generate", self.run_check()[0])


ARCH_SPEC = '''LAYER_ORDER: tuple[str, ...] = ("Base", "Store", "Core", "Ops", "Edge")
MODULE_LAYERS: dict[str, str] = {
    **dict.fromkeys(("vocab", "util"), "Base"),
    "store": "Store",
    **dict.fromkeys(("core",), "Core"),
    "ops": "Ops",
    **dict.fromkeys(("dashboard", ""), "Edge"),
}
PURE_CORE_RATCHET: dict[str, frozenset[str]] = {"core.calc": frozenset(), "vocab": frozenset({"json"})}
'''
ARCH_FILES = {
    "src/factonio/__init__.py": '"""Root plugin.\n\nDetails."""\nfrom . import ops\n',
    "src/factonio/vocab.py": '"""Vocabulary terms."""\n',
    "src/factonio/util.py": '"""Utility helpers."""\nfrom .vocab import TERM\n',
    "src/factonio/store.py": "import os\nfrom os import path\nfrom . import vocab\n",
    "src/factonio/core/__init__.py": '"""Core package."""\nfrom .calc import f\n',
    "src/factonio/core/calc.py": "from factonio.store import s\nimport factonio.util\n\n\ndef g():\n    from ..vocab import v\n",
    "src/factonio/ops.py": '"""Operations."""\nfrom .core import calc\nfrom .store import x\n',
    # Single-file package without `__init__.py`: the lexicographically first file supplies the summary.
    "dashboard/plugin_api.py": ('"""Dashboard routes."""\nimport importlib\n_PKG_NAME = "factonio"\n'
                                '_ops = importlib.import_module(f"{_PKG_NAME}.ops")\n_gone = importlib.import_module(f"{_PKG_NAME}.gone")\n'
                                '\n\ndef h():\n    from .. import vocab\n'),
    "dashboard/zz_extra.py": '"""Later file."""\n\n\ndef k():\n    from . import plugin_api\n',
    "tools/tool.py": "from factonio import ops\n",
    ".hidden/x.py": "import factonio.ops\n",
}
DEPCRUISE_PAYLOAD = {"modules": [
    {"source": "src/desktop/index.tsx",
     "dependencies": [{"resolved": "src/desktop/views/App.tsx"}, {"resolved": "react"}]},
    {"source": "src/desktop/views/App.tsx",
     "dependencies": [{"resolved": "src/desktop/api/clock.ts"}, {"resolved": "src/desktop/views/Other.tsx"}]},
    {"source": "src/desktop/views/Other.tsx", "dependencies": []},
    {"source": "src/desktop/api/clock.ts", "dependencies": [{"resolved": "src/desktop/pure/time.ts"}]},
    {"source": "src/desktop/pure/time.ts"},
    {"source": "src/desktop/pure/time.test.ts",
     "dependencies": [{"resolved": "bun:test"}, {"resolved": "src/desktop/pure/time.ts"}]},
    {"source": "src/desktop/views/App.test.tsx", "dependencies": [{"resolved": "src/desktop/types/t.ts"}]},
    {"source": "src/desktop/test/render.tsx", "dependencies": [{"resolved": "src/desktop/index.tsx"}]},
    {"source": "node_modules/react/index.js", "dependencies": []},
    {"source": "bun:test"},
    {"source": "@hermes/plugin-sdk"},
    {"source": "src/desktop/extra/x.ts", "dependencies": [{"resolved": "src/desktop/types/t.ts"}]},
    {"source": "src/desktop/types/t.ts"},
]}


class _ArchRepo(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        for rel, text in {**ARCH_FILES, "tests/test_architecture_invariants.py": ARCH_SPEC}.items():
            self.write(rel, text)
        patcher = mock.patch.object(archmap.shutil, "which", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, rel: str, text: str) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def run_map(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = archmap.main(["--repo", str(self.root), *argv])
        return code, out.getvalue(), err.getvalue()

    def run_json(self, *argv: str) -> dict:
        code, out, err = self.run_map("--json", *argv)
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def assert_fails(self, message: str, *argv: str, code: int = 1) -> str:
        out_path = self.root / "map.md"
        got, out, err = self.run_map("--out", str(out_path), *argv)
        self.assertEqual((got, out), (code, ""), err)
        self.assertIn(message, err)
        self.assertFalse(out_path.exists(), "nothing is written on failure")
        return err


class TestArchMapSpec(unittest.TestCase):
    MINI = 'LAYER_ORDER = ("A", "B")\nMODULE_LAYERS = {"x": "A", **dict.fromkeys(("y", ""), "B")}\nPURE_CORE_RATCHET = {}\n'

    def test_parses_spreads_direct_entries_and_ratchet(self) -> None:
        spec = archmap.parse_layer_spec(ARCH_SPEC)
        self.assertEqual(spec.layer_order, ("Base", "Store", "Core", "Ops", "Edge"))
        self.assertEqual(dict(spec.module_layers), {"vocab": "Base", "util": "Base", "store": "Store", "core": "Core",
                                                    "ops": "Ops", "dashboard": "Edge", "": "Edge"})
        self.assertEqual(dict(spec.pure_core), {"core.calc": frozenset(), "vocab": frozenset({"json"})})
        self.assertEqual(archmap.parse_layer_spec(self.MINI).module_layers, {"x": "A", "y": "B", "": "B"})

    def test_missing_malformed_empty_or_unknown_specs_fail_closed(self) -> None:
        cases = {
            "does not define PURE_CORE_RATCHET": self.MINI.replace("PURE_CORE_RATCHET = {}\n", ""),
            "LAYER_ORDER must be a non-empty": self.MINI.replace('("A", "B")', "()"),
            "MODULE_LAYERS is empty": self.MINI.replace('{"x": "A", **dict.fromkeys(("y", ""), "B")}', "{}"),
            "to unknown layer 'Nope'": self.MINI.replace('"x": "A"', '"x": "Nope"'),
            "MODULE_LAYERS maps 'x' twice": self.MINI.replace('"x": "A"', '"x": "A", "x": "B"'),
            "MODULE_LAYERS must be a dict literal": self.MINI.replace('{"x"', 'dict(x=1) or {"x"'),
            "a ** spread must be dict.fromkeys": self.MINI.replace("dict.fromkeys", "make"),
            "expected a string literal": self.MINI.replace('"x": "A"', 'X: "A"'),
            "must be frozenset()": self.MINI.replace("PURE_CORE_RATCHET = {}", 'PURE_CORE_RATCHET = {"x": set()}'),
            "does not parse": "LAYER_ORDER = (\n",
            "LAYER_ORDER: expected a literal collection": self.MINI.replace('("A", "B")', '"A"'),
            "PURE_CORE_RATCHET must be a dict literal": self.MINI.replace("PURE_CORE_RATCHET = {}", "PURE_CORE_RATCHET = []"),
        }
        for message, source in cases.items():
            with self.subTest(message=message), self.assertRaises(ValueError) as ctx:
                archmap.parse_layer_spec(source)
            self.assertIn(message, str(ctx.exception))


class TestArchMapGraph(unittest.TestCase):
    def test_transitive_reduction_drops_only_implied_edges(self) -> None:
        graph = {"a": {"b", "c", "d"}, "b": {"d"}, "c": {"d"}, "d": set()}
        self.assertEqual(archmap.transitive_reduction(graph), [("a", "b"), ("a", "c"), ("b", "d"), ("c", "d")])

    def test_component_level_cycle_without_a_module_cycle_fails(self) -> None:
        spec = archmap.LayerSpec(("L",), {"x": "L", "y": "L"}, {})
        scan = archmap.ModuleScan
        scans = {"x.a": scan(frozenset({"y"}), frozenset()), "y": scan(frozenset(), frozenset({"x.b"})),
                 "x.b": scan(frozenset(), frozenset())}
        self.assertEqual(archmap.validate_graph(spec, scans), ["import cycle between components: x, y"])


class TestArchMapCli(_ArchRepo):
    def test_json_map_reports_backbone_wiring_hubs_and_inventory(self) -> None:
        report = self.run_json("--no-desktop")
        self.assertEqual((report["mode"], report["repo"]), ("map", str(self.root)))
        self.assertEqual(report["edges"]["backbone"], [
            ["__init__", "ops"], ["core", "store"], ["core", "util"], ["dashboard", "ops"], ["ops", "core"],
            ["store", "vocab"], ["util", "vocab"]])
        self.assertEqual(len(report["edges"]["direct"]), 10)
        self.assertEqual(report["edges"]["upper_layer_wiring"], [["__init__", "ops"], ["dashboard", "ops"], ["ops", "core"]])
        self.assertEqual([(h["component"], h["fan_in"], h["callers"]) for h in report["hubs"]], [
            ("vocab", 4, ["core", "dashboard", "store", "util"]), ("store", 2, ["core", "ops"]), ("util", 1, ["core"])])
        self.assertEqual(report["layers"][4], {"name": "Edge", "rank": 4, "components": ["__init__", "dashboard"]})
        rows = {c["name"]: c for c in report["components"]}
        self.assertEqual(list(rows), ["__init__", "core", "dashboard", "ops", "store", "util", "vocab"])
        self.assertEqual({n: c["summary"] for n, c in rows.items()}, {
            "__init__": "Root plugin.", "core": "Core package.", "dashboard": "Dashboard routes.", "ops": "Operations.",
            "store": "", "util": "Utility helpers.", "vocab": "Vocabulary terms."})
        self.assertEqual(rows["core"], {"name": "core", "layer": "Core", "files": 2, "loc": 8, "fan_in": 1, "fan_out": 3,
                                        "pure_core_modules": ["core.calc"], "summary": "Core package."})
        self.assertEqual(report["pure_core_ratchet"], {"core.calc": [], "vocab": ["json"]})
        self.assertEqual(report["desktop"], {"status": "skipped", "reason": "disabled by --no-desktop"})

    def test_markdown_to_stdout_and_out_is_byte_identical(self) -> None:
        code, text, err = self.run_map("--no-desktop")
        self.assertEqual((code, err), (0, ""))
        for needle in ("flowchart TB", "## Backbone Spine", "## Upper-Layer Direct Wiring", "## Lower-Layer Hub Fan-In",
                       "## Component Inventory", "### Edge", "| vocab | 1 | 1 | 4 | 0 | vocab | Vocabulary terms. |",
                       "## Desktop UI Layers", "_Skipped: disabled by --no-desktop._"):
            self.assertIn(needle, text)
        out = self.root / "map.md"
        for _ in range(2):
            self.assertEqual(self.run_map("--no-desktop", "--out", str(out)), (0, "", ""))
            self.assertEqual(out.read_text(encoding="utf-8"), text)

    def test_focus_maps_internals_and_external_neighbours(self) -> None:
        focus = self.run_json("--focus", "core")
        self.assertEqual(focus, {
            "mode": "focus", "component": "core", "layer": "Core", "summary": "Core package.",
            "internal_modules": ["core", "core.calc"],
            "internal_edges": [{"from": "core", "to": "core.calc", "kind": "top"}],
            "external_callers": {"components": ["ops"], "modules": [["ops", "core.calc"]]},
            "external_callees": {"components": ["store", "util", "vocab"],
                                 "modules": [["core.calc", "store"], ["core.calc", "util"], ["core.calc", "vocab"]]},
        })
        self.assertEqual(self.run_json("--focus", "__init__"), self.run_json("--focus", ""))
        self.assertEqual(self.run_json("--focus", "__init__")["external_callees"]["modules"], [["__init__", "ops"]])
        code, text, _ = self.run_map("--focus", "dashboard")
        self.assertEqual(code, 0)
        for needle in ("# Component Focus: dashboard", "n1 -.-> n0", "## External Callees",
                       "| dashboard.plugin_api | vocab |"):
            self.assertIn(needle, text)
        self.assert_fails("unknown component 'nope'", "--focus", "nope", code=2)

    def test_violations_fail_closed_without_writing(self) -> None:
        self.write("src/factonio/extra.py", "")
        self.assert_fails("unmapped production component: extra")
        (self.root / "src/factonio/extra.py").write_bytes(b"\xff")
        self.assert_fails("cannot read src/factonio/extra.py")
        (self.root / "src/factonio/extra.py").unlink()
        cases = {
            "src/factonio/vocab.py": ("from . import util\n", "import cycle between modules: util, vocab"),
            "src/factonio/util.py": ("from . import store\n", "upward layer edge: util (Base) -> store (Store)"),
        }
        for rel, (text, message) in cases.items():
            with self.subTest(rel=rel):
                original = (self.root / rel).read_text(encoding="utf-8")
                self.write(rel, text)
                self.assert_fails(message, "--no-desktop")
                self.write(rel, original)
        self.write("src/factonio/vocab.py", "import factonio\n")
        err = self.assert_fails("upward layer edge: vocab (Base) -> __init__ (Edge)", "--no-desktop")
        self.assertIn("import cycle between components: __init__, core, ops, store, util, vocab", err)
        self.write("src/factonio/vocab.py", "def f():\n    from . import util\n")
        err = self.assert_fails("import cycle between components: util, vocab", "--json")
        self.assertIn("import cycle between modules: util, vocab", err)

    def test_missing_spec_and_unwritable_out_fail(self) -> None:
        (self.root / "tests" / "test_architecture_invariants.py").unlink()
        self.assert_fails("cannot read tests/test_architecture_invariants.py")
        self.write("tests/test_architecture_invariants.py", ARCH_SPEC)
        code, _, err = self.run_map("--no-desktop", "--out", str(self.root / "missing" / "map.md"))
        self.assertEqual(code, 1)
        self.assertIn("cannot write", err)
        self.assertEqual(list((self.root).glob("**/.map.md.*tmp")), [])

    def test_unlistable_or_symlinked_production_subtree_fails_closed(self) -> None:
        self.write("src/factonio/secret/unexpected.py", "")
        scandir = os.scandir
        secret = self.root / "src/factonio/secret"

        def scandir_denying_secret(path: str) -> object:
            if Path(path) == secret:
                raise PermissionError(13, "Permission denied", path)
            return scandir(path)

        with mock.patch.object(archmap.os, "scandir", side_effect=scandir_denying_secret):
            err = self.assert_fails(f"cannot list {secret}: Permission denied", "--no-desktop")
        self.assertNotIn("Traceback", err)
        if hasattr(os, "geteuid") and os.geteuid() != 0:
            os.chmod(secret, 0)
            self.addCleanup(os.chmod, secret, stat.S_IRWXU)
            self.assert_fails(f"cannot list {secret}", "--no-desktop")
            os.chmod(secret, stat.S_IRWXU)
        (self.root / "src/factonio/linked").symlink_to(self.root / "src/factonio/core", target_is_directory=True)
        self.assert_fails("src/factonio/linked is a symlinked directory", "--no-desktop")
        (self.root / "src/factonio/linked").unlink()
        (self.root / "src/factonio/broken.py").symlink_to(self.root / "gone.py")
        self.assert_fails("cannot read src/factonio/broken.py", "--no-desktop")
        (self.root / "src/factonio/broken.py").unlink()
        for repo in (self.root / "absent", self.root / "src/factonio/vocab.py"):
            with self.subTest(repo=repo):
                code, out, err = self.run_map("--repo", str(repo), "--no-desktop")
                self.assertEqual((code, out), (1, ""))
                self.assertIn("cannot read tests/test_architecture_invariants.py", err)

    def test_only_the_src_package_and_dashboard_are_scanned(self) -> None:
        self.write("__init__.py", "from .src.factonio import register\n")
        self.write("loose.py", "import factonio.nope\n")
        self.assertEqual(self.run_json("--no-desktop")["components"][0]["files"], 1)
        (self.root / "src" / "factonio").rename(self.root / "src" / "moved")
        self.assert_fails("src/factonio must be a real directory holding the production package", "--no-desktop")
        (self.root / "src" / "factonio").symlink_to(self.root / "src" / "moved", target_is_directory=True)
        self.assert_fails("src/factonio must be a real directory holding the production package", "--no-desktop")

    def test_out_uses_a_private_temporary_file(self) -> None:
        out, victim = self.root / "map.md", self.root / "victim.txt"
        victim.write_text("keep", encoding="utf-8")
        (self.root / ".map.md.tmp").symlink_to(victim)
        self.assertEqual(self.run_map("--no-desktop", "--out", str(out))[0], 0)
        self.assertEqual(victim.read_text(encoding="utf-8"), "keep")
        self.assertTrue(out.is_file() and not out.is_symlink())
        (self.root / ".map.md.tmp").unlink()
        (self.root / ".map.md.tmp").mkdir()
        self.assertEqual(self.run_map("--no-desktop", "--json", "--out", str(out)), (0, "", ""))
        self.assertEqual(json.loads(out.read_text(encoding="utf-8"))["mode"], "map")
        self.assertEqual(sorted(p.name for p in self.root.glob(".map.md*")), [".map.md.tmp"])

    def test_interleaved_out_writers_both_succeed(self) -> None:
        out, replace, results, calls = self.root / "map.md", os.replace, [], []

        def replace_after_second_writer(src: str, dst: Path) -> None:
            calls.append(src)
            if len(calls) == 1:
                results.append(archmap.write_output("second", str(out)))
            replace(src, dst)

        with mock.patch.object(archmap.os, "replace", side_effect=replace_after_second_writer):
            results.append(archmap.write_output("first", str(out)))
        self.assertEqual(results, [0, 0])
        self.assertEqual(out.read_text(encoding="utf-8"), "first")
        self.assertEqual([p.name for p in self.root.glob(".map.md*")], [])

    def test_runs_stdlib_only_under_python_dash_s(self) -> None:
        proc = subprocess.run([sys.executable, "-S", str(PLUGIN_ROOT / "tools" / "generate_arch_map.py"),
                               "--repo", str(self.root), "--no-desktop", "--json"],
                              cwd=self.root, capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["edges"]["upper_layer_wiring"][0], ["__init__", "ops"])


class TestArchMapDesktop(_ArchRepo):
    def install_depcruise(self, stdout: str, exit_code: int = 0) -> None:
        self.write(".dependency-cruiser.cjs", "module.exports = {};\n")
        (self.root / "src/desktop").mkdir(parents=True, exist_ok=True)
        shim = self.write("node_modules/.bin/depcruise", (
            f"#!{sys.executable}\nimport json, sys\n"
            "open('argv.json', 'w', encoding='utf-8').write(json.dumps(sys.argv[1:]))\n"
            f"sys.stdout.write({stdout!r})\nsys.exit({exit_code})\n"))
        os.chmod(shim, stat.S_IRWXU)

    def test_parse_depcruise_keeps_production_layers_only(self) -> None:
        self.assertEqual(archmap.parse_depcruise(DEPCRUISE_PAYLOAD), {
            "status": "ok",
            "layers": [{"layer": "index.tsx", "files": 1}, {"layer": "views/", "files": 2}, {"layer": "api/", "files": 1},
                       {"layer": "pure/", "files": 1}, {"layer": "types/", "files": 1}, {"layer": "extra/", "files": 1}],
            "edges": [["index.tsx", "views/"], ["views/", "api/"], ["api/", "pure/"], ["extra/", "types/"]],
        })
        for bad in ([], {"modules": {}}, {"modules": [{"dependencies": []}]},
                    {"modules": [{"source": "src/desktop/a.ts", "dependencies": [{"resolved": 1}]}]}):
            with self.subTest(bad=bad), self.assertRaises(archmap.DesktopError):
                archmap.parse_depcruise(bad)

    def test_missing_depcruise_skips_by_default_and_fails_when_required(self) -> None:
        self.assert_fails("depcruise not found", "--require-desktop")
        code, out, err = self.run_map("--json")
        self.assertEqual(code, 0)
        self.assertIn("warning: Desktop UI scan skipped: depcruise not found", err)
        self.assertEqual(json.loads(out)["desktop"]["status"], "skipped")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            archmap.main(["--repo", str(self.root), "--no-desktop", "--require-desktop"])
        self.assertEqual(ctx.exception.code, 2)

    def test_focus_skips_optional_desktop_scan_but_honours_require_desktop(self) -> None:
        self.assert_fails("depcruise not found", "--focus", "core", "--require-desktop", "--json")
        self.install_depcruise("", exit_code=3)
        self.assert_fails("depcruise exited 3", "--focus", "core", "--require-desktop")
        self.assertEqual(self.run_map("--focus", "core", "--json")[::2], (0, ""))
        self.install_depcruise(json.dumps(DEPCRUISE_PAYLOAD))
        self.assertEqual(self.run_json("--focus", "core", "--require-desktop")["component"], "core")

    def test_required_depcruise_runs_and_renders_layers(self) -> None:
        self.install_depcruise(json.dumps(DEPCRUISE_PAYLOAD))
        desktop = self.run_json("--require-desktop")["desktop"]
        self.assertEqual(desktop, archmap.parse_depcruise(DEPCRUISE_PAYLOAD))
        self.assertEqual(json.loads((self.root / "argv.json").read_text(encoding="utf-8")), list(archmap.DEPCRUISE_ARGS))
        code, text, err = self.run_map("--require-desktop")
        self.assertEqual((code, err), (0, ""))
        self.assertIn('subgraph g0["src/desktop"]', text)
        self.assertIn("| extra/ | 1 |", text)

    def test_failing_or_invalid_depcruise_fails_closed_only_when_required(self) -> None:
        self.install_depcruise("", exit_code=3)
        self.assert_fails("depcruise exited 3", "--require-desktop")
        code, out, err = self.run_map("--json")
        self.assertEqual((code, json.loads(out)["desktop"]["status"]), (0, "skipped"))
        self.assertIn("warning: Desktop UI scan skipped: depcruise exited 3", err)
        self.install_depcruise("not json")
        self.assert_fails("depcruise printed invalid JSON", "--require-desktop")
        (self.root / ".dependency-cruiser.cjs").unlink()
        self.assert_fails(".dependency-cruiser.cjs not found", "--require-desktop")


SCAN_TOOL = PLUGIN_ROOT / "tools" / "check_hermes_security_scan.py"
STUB_SCANNER = """import json, os
from pathlib import Path
from types import SimpleNamespace
PLUGIN_SCANNER_VERSION = "stub-v1"
def scan_plugin(plugin_dir):
    seen = {"dir": str(plugin_dir), "files": sorted(p.relative_to(plugin_dir).as_posix() for p in plugin_dir.rglob("*"))}
    Path(os.environ["STUB_SEEN"]).write_text(json.dumps(seen))
    spec = json.loads((plugin_dir / "scan.json").read_text())
    if "crash" in spec:
        raise RuntimeError(spec["crash"])
    return SimpleNamespace(verdict=spec["verdict"], findings=[SimpleNamespace(**f) for f in spec["findings"]])
"""


def _finding(severity: str, file: str, line: int, match: str = "m", category: str = "c") -> dict:
    return {"severity": severity, "pattern_id": f"{severity}_id", "category": category, "file": file, "line": line,
            "match": match}


class TestHermesSecurityScan(unittest.TestCase):
    """`tools/check_hermes_security_scan.py` end to end against a stub Hermes checkout and real temporary Git
    history: the stub's verdict comes from the committed ``scan.json`` it is handed."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.hermes = self.tmp / "hermes"
        (self.hermes / "hermes_cli").mkdir(parents=True)
        (self.hermes / "hermes_cli" / "__init__.py").write_text("")
        (self.hermes / "hermes_cli" / "plugins_install_scan.py").write_text(STUB_SCANNER)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.seen = self.tmp / "seen.json"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(STUB_SEEN=str(self.seen), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                        TMPDIR=str(self.tmp))
        self.git("init", "-q")

    def git(self, *args: str) -> None:
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=self.repo,
                       env=self.env, check=True, capture_output=True)

    def commit(self, verdict: str, findings: list[dict], **extra: str) -> None:
        (self.repo / "scan.json").write_text(json.dumps({"verdict": verdict, "findings": findings, **extra}))
        self.git("add", "-A")
        self.git("commit", "-qm", "c")

    def scan(self, *args: str, hermes: Path | None = None, env: dict | None = None) -> tuple[int, str, str]:
        proc = subprocess.run([sys.executable, "-B", str(SCAN_TOOL), "--repo-dir", str(self.repo), "--hermes-dir",
                               str(hermes or self.hermes), *args], env=env or self.env, capture_output=True,
                              text=True, timeout=120)
        return proc.returncode, proc.stdout, proc.stderr

    def both(self) -> tuple[int, str, dict]:
        """Text and JSON runs of one commit: same exit decision, JSON is one object."""
        code, text, _ = self.scan()
        json_code, out, err = self.scan("--json")
        self.assertEqual((code, err), (json_code, ""))
        return code, text, json.loads(out)

    def assert_cleaned(self) -> None:
        self.assertFalse(Path(json.loads(self.seen.read_text())["dir"]).parent.exists())

    def test_safe_commit_passes_on_the_committed_snapshot_of_a_dirty_checkout(self) -> None:
        self.commit("safe", [_finding("medium", "a.py", 3), _finding("low", "b.md", 1)])
        (self.repo / "scan.json").write_text(json.dumps({"verdict": "dangerous", "findings": []}))
        (self.repo / "staged.txt").write_text("x")
        self.git("add", "staged.txt")
        (self.repo / "untracked.txt").write_text("x")
        code, text, report = self.both()
        self.assertEqual(code, 0)
        self.assertEqual(report, {"scanner_version": "stub-v1", "verdict": "safe",
                                  "counts": {"critical": 0, "high": 0, "medium": 1, "low": 1}, "findings": []})
        self.assertIn("Hermes install scan (stub-v1): safe\ncounts: critical=0 high=0 medium=1 low=1\n", text)
        self.assertEqual(json.loads(self.seen.read_text())["files"], ["scan.json"])
        self.assert_cleaned()

    def test_caution_reports_high_findings_and_fails(self) -> None:
        self.commit("caution", [_finding("medium", "m.py", 2), _finding("high", "src/x.py", 9, "chmod")])
        code, text, report = self.both()
        self.assertEqual((code, report["verdict"]), (1, "caution"))
        self.assertEqual(report["counts"], {"critical": 0, "high": 1, "medium": 1, "low": 0})
        self.assertEqual(report["findings"], [{"severity": "high", "pattern_id": "high_id", "file": "src/x.py",
                                               "line": 9, "match": "chmod"}])
        self.assertIn("HIGH high_id src/x.py:9: chmod", text)

    def test_dangerous_lists_every_blocking_location_with_secrets_masked_and_controls_escaped(self) -> None:
        self.commit("dangerous", [_finding("high", "h.py", 4, "a\x1b[31mb"),
                                  _finding("critical", "k.py", 7, "ABCD" + "z" * 20, "credential_exposure")])
        code, text, report = self.both()
        self.assertEqual((code, report["verdict"]), (1, "dangerous"))
        self.assertEqual([(f["severity"], f["file"], f["line"]) for f in report["findings"]],
                         [("critical", "k.py", 7), ("high", "h.py", 4)])
        self.assertIn("CRITICAL critical_id k.py:7: ABCD...[24 chars redacted]\n", text)
        self.assertIn("HIGH high_id h.py:4: a\\x1b[31mb\n", text)
        self.assertNotIn("z" * 20, text + json.dumps(report))
        self.assertNotIn("\x1b", text)

    def test_unknown_verdicts_fail_and_errors_fail_closed_with_cleanup(self) -> None:
        self.commit("weird", [])
        code, _, report = self.both()
        self.assertEqual((code, report["verdict"]), (1, "weird"))
        for spec, findings, needle in ((dict(crash="boom"), [], "scan failed: RuntimeError: boom"),
                                       ({}, [_finding("bogus", "a", 1)], "unknown severity 'bogus'"),
                                       ({}, [{**_finding("high", "a", 1), "severity": ["high"]}],
                                        "unknown severity \"['high']\"")):
            with self.subTest(needle=needle):
                self.commit("safe", findings, **spec)
                for args in ((), ("--json",)):
                    code, out, err = self.scan(*args)
                    self.assertEqual((code, out), (2, ""))
                    self.assertIn(needle, err)
                self.assert_cleaned()

    def test_missing_head_repo_or_scanner_checkout_is_an_error(self) -> None:
        code, out, err = self.scan("--json")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("error: git rev-parse failed", err)
        self.commit("safe", [])
        code, out, err = self.scan(hermes=self.tmp / "absent")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("has no hermes_cli/plugins_install_scan.py", err)
        (self.hermes / "hermes_cli" / "plugins_install_scan.py").write_text("raise ImportError('no yaml')\n")
        code, out, err = self.scan()
        self.assertEqual((code, out), (2, ""))
        self.assertIn("cannot load the Hermes scanner: no yaml", err)

    def test_archive_entries_escaping_the_staging_directory_are_refused(self) -> None:
        (self.repo / "escape").symlink_to(self.tmp / "hermes")
        self.commit("safe", [])
        code, out, err = self.scan()
        self.assertEqual((code, out), (2, ""))
        self.assertIn("cannot stage the HEAD archive", err)
        self.assertFalse(self.seen.exists())
        self.assertEqual([p.name for p in self.tmp.iterdir() if p.name.startswith("hermes-scan-")], [])

    def test_checkout_local_and_global_attributes_cannot_alter_the_committed_snapshot(self) -> None:
        (self.repo / "hidden.py").write_text("x")
        (self.repo / "meta.txt").write_text("x")
        (self.repo / ".gitattributes").write_text("meta.txt export-ignore\n")
        self.commit("$Format:safe$", [])
        (self.repo / ".git" / "info" / "attributes").write_text("hidden.py export-ignore\nscan.json export-subst\n")
        (self.tmp / "attrs").write_text("hidden.py export-ignore\n*.json export-subst\n")
        (self.tmp / "gitconfig").write_text(f"[core]\n\tattributesFile = {self.tmp / 'attrs'}\n")
        for env in (self.env, {**self.env, "GIT_CONFIG_GLOBAL": str(self.tmp / "gitconfig")}):
            code, out, err = self.scan("--json", env=env)
            self.assertEqual((code, json.loads(out)["verdict"], err), (1, "$Format:safe$", ""))
            self.assertEqual(json.loads(self.seen.read_text())["files"], [".gitattributes", "hidden.py", "scan.json"])
            self.assert_cleaned()

    def test_sha256_repository_scans_its_committed_snapshot(self) -> None:
        shutil.rmtree(self.repo / ".git")
        self.git("init", "-q", "--object-format=sha256")
        self.commit("safe", [])
        (self.repo / ".git" / "info").mkdir(exist_ok=True)
        (self.repo / ".git" / "info" / "attributes").write_text("scan.json export-ignore\n")
        (self.repo / "scan.json").write_text(json.dumps({"verdict": "dangerous", "findings": []}))
        (self.repo / "dirty.txt").write_text("x")
        code, text, report = self.both()
        self.assertEqual((code, report["verdict"]), (0, "safe"))
        self.assertIn("PASS: safe", text)
        self.assertEqual(json.loads(self.seen.read_text())["files"], ["scan.json"])
        self.assert_cleaned()

    def test_inherited_git_environment_cannot_redirect_repo_dir(self) -> None:
        self.commit("dangerous", [_finding("critical", "k.py", 1)])
        other = self.tmp / "other"
        subprocess.run(["git", "init", "-q", str(other)], env=self.env, check=True, capture_output=True)
        (other / "scan.json").write_text(json.dumps({"verdict": "safe", "findings": []}))
        for args in (("add", "scan.json"), ("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "c")):
            subprocess.run(["git", "-C", str(other), *args], env=self.env, check=True, capture_output=True)
        git_dir = other / ".git"
        env = {**self.env, "GIT_DIR": str(git_dir), "GIT_WORK_TREE": str(other), "GIT_COMMON_DIR": str(git_dir),
               "GIT_INDEX_FILE": str(git_dir / "index"), "GIT_OBJECT_DIRECTORY": str(git_dir / "objects"),
               "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.attributesFile", "GIT_CONFIG_VALUE_0": "/x"}
        code, out, err = self.scan("--json", env=env)
        report = json.loads(out)
        self.assertEqual((code, report["verdict"], report["counts"]["critical"], err), (1, "dangerous", 1, ""))

    def test_prose_code_span_pattern_is_unchanged(self) -> None:
        tick = "\x60"
        base = re.compile("(?<!X)(X+)(?!X)(.+?)(?<!X)\\1(?!X)".replace("X", tick))
        self.assertEqual((integrity.PROSE_CODE_SPAN_RE.pattern, integrity.PROSE_CODE_SPAN_RE.flags),
                         (base.pattern, base.flags))


@unittest.skipUnless(getattr(os, "O_PATH", 0), "Linux O_PATH descriptor recovery")
class TestDescriptorChmodRecovery(unittest.TestCase):
    """The three ``O_PATH`` chmod paths recover a mode-0000 directory through its pinned descriptor and never change a
    symlink's target or a directory swapped in after the scan."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.locked, self.target = self.root / "locked", self.root / "target"
        for d in (self.locked, self.target):
            d.mkdir()
            d.chmod(0)
            self.addCleanup(d.chmod, 0o700)
        (self.root / "link").symlink_to(self.target)
        self.fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, self.fd)

    def modes(self) -> tuple[int, int]:
        return stat.S_IMODE(self.locked.stat().st_mode), stat.S_IMODE(self.target.stat().st_mode)

    def test_fs_primitives_fchmod_nofollow(self) -> None:
        from factonio.harness.runtime_parts.fs_primitives import fchmod_nofollow

        fchmod_nofollow(self.root, "link", 0o700, directory=True)
        fchmod_nofollow(self.root, "locked", 0o700, directory=True)
        self.assertEqual(self.modes(), (0o700, 0))

    def test_work_root_owner_rwx_at(self) -> None:
        from factonio.harness.work_root import _owner_rwx_at

        self.assertIsNone(_owner_rwx_at(self.fd, "link", 0, None))
        st = self.locked.lstat()
        self.assertEqual(_owner_rwx_at(self.fd, "locked", 0, None), (st.st_dev, st.st_ino))
        self.assertEqual(self.modes(), (0o700, 0))

    def test_worktree_fs_owner_rwx(self) -> None:
        from factonio.repos.worktree_fs import owner_rwx

        st = self.target.lstat()
        with self.assertRaises(OSError):  # "locked" is not the scanned directory: refused, left alone
            owner_rwx(self.fd, "locked", (st.st_dev, st.st_ino))
        self.assertEqual(self.modes(), (0, 0))
        st = self.locked.lstat()
        owner_rwx(self.fd, "locked", (st.st_dev, st.st_ino))
        self.assertEqual(self.modes(), (0o700, 0))


if __name__ == "__main__":
    unittest.main()
