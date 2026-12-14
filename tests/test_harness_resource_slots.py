"""Shared host resource slots (#475): the owner's `settings.resources`, the `resources.db` FIFO slot store, and the
`run_harness_hooks` hand-off, waiting messages and crash recovery."""

from __future__ import annotations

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


if __name__ == "__main__":
    unittest.main()
