"""Exercise the observation fixture without relying on automatic plugin discovery."""

from __future__ import annotations

import os
import subprocess
import sys
import unittest


class TestInsightsHookIsolation(unittest.TestCase):
    def test_primary_turn_without_automatic_discovery(self) -> None:
        # Hermes safe mode leaves a fresh manager empty, just like an abandoned plugin load.
        target = (
            "tests.test_insights_observation.TestObservationPublicHook."
            "test_observation_records_exact_runs_follows_compaction_and_counts_a_replay_once"
        )
        result = subprocess.run(
            [sys.executable, "-B", "-m", "unittest", "-v", target],
            env={**os.environ, "HERMES_SAFE_MODE": "1"},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=120,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn(target, result.stdout)
        self.assertRegex(result.stdout, r"(?m)^OK$")  # not OK (skipped=1)


if __name__ == "__main__":
    unittest.main()
