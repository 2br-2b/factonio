"""Shared host resource slots (#475): the owner's `settings.resources`, the `resources.db` FIFO slot store, and the
`run_harness_hooks` hand-off, waiting messages and crash recovery."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from tests._env import PLUGIN_ROOT, isolated_hermes_home

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))


def _write_resources(home: Path, body: str) -> None:
    (home / "config.yaml").write_text(
        "plugins:\n  entries:\n    factonio:\n      settings:\n" + body, encoding="utf-8")


class TestHostResources(unittest.TestCase):
    def test_absent_is_empty_and_values_are_parsed(self):
        from factonio.config.config import resolve_host_resources

        with isolated_hermes_home() as home:
            self.assertEqual(resolve_host_resources(), {})
            _write_resources(home, "        resources:\n          browser: 1\n          port: ['10001']\n")
            self.assertEqual(resolve_host_resources(), {"browser": ("0",), "port": ("10001",)})

    def test_corrupt_config_or_bad_value_raises(self):
        from factonio.config.config import resolve_host_resources

        with isolated_hermes_home() as home:
            for body in ("        resources: 3\n", "        resources:\n          browser: 0\n"):
                _write_resources(home, body)
                with self.subTest(body=body), self.assertRaises(ValueError):
                    resolve_host_resources()
            (home / "config.yaml").write_text("plugins: [\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                resolve_host_resources()


class TestHookSchema(unittest.TestCase):
    HOOK = {"name": "e2e", "kind": "custom", "command": "true", "resources": {"port": 1, "browser": 1}}

    def test_resources_are_validated_sorted_and_v3_only(self):
        from factonio.harness import schema as hs

        self.assertEqual(hs.validate_hooks([self.HOOK])[0]["resources"], {"browser": 1, "port": 1})
        for bad in ({}, {"browser": 0}, {"Browser": 1}, [1]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                hs.validate_hooks([{**self.HOOK, "resources": bad}])
        self.assertIn("resources", hs.V3_ONLY_HOOK_KEYS)
        self.assertTrue(hs.hook_report_version_errors({"schema_version": 2}, [self.HOOK]))
        self.assertEqual(hs.hook_report_version_errors({"schema_version": 3}, [self.HOOK]), [])

    def test_adding_a_claim_keeps_the_approval_digest(self):
        from factonio.harness import approval as ha
        from tests.test_harness_exclusive_hooks import _harness_repo, _set_hooks

        with isolated_hermes_home() as home:
            repo, _ = _harness_repo(home)
            manifest = json.loads((repo / ".factonio" / "harness.json").read_text(encoding="utf-8"))
            digest = ha.compute_harness_command_digest(manifest)[0]
            live = _set_hooks(repo, [{**manifest["hooks"][0], "resources": {"browser": 1}}, manifest["hooks"][1]])
            self.assertEqual(ha.compute_harness_command_digest(live)[0], digest)


if __name__ == "__main__":
    unittest.main()
