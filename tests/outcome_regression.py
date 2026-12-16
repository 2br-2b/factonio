"""One parameterized regression through the registered Factonio CLI. Run from the checkout root."""

import argparse
import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factonio.entrypoints.commands import handle_cli, setup_parser


def check_cli_outcome(test: unittest.TestCase, unit: str) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        db = home / "kanban.db"
        parser = argparse.ArgumentParser(prog="hermes factonio")
        setup_parser(parser)
        if unit == "retry-budget":
            with contextlib.closing(sqlite3.connect(db)) as conn:
                conn.executescript("""
                    CREATE TABLE tasks (id, title, status, tenant, skills, created_at, completed_at,
                                        consecutive_failures, result, body, assignee);
                    CREATE TABLE task_runs (id, task_id, started_at, ended_at, outcome, metadata, error);
                    INSERT INTO tasks VALUES ('a','[build] A','done','proof','["factonio:build"]',1,9,
                                              0,'ok','- Unit: `alpha`','factonio');
                    INSERT INTO task_runs VALUES (1,'a',1,2,'rate_limited','{}',NULL),
                                                 (2,'a',3,4,'reclaimed','{}','manual_reclaim: switch model'),
                                                 (3,'a',5,9,'completed','{}',NULL);
                """)
            argv = ["metrics", "--workstream", "proof", "--range", "all", "--json"]
        elif unit == "authorization-shapes":
            a, b = home / "a.json", home / "b.json"
            action = {"tool": "terminal", "args": {"command": "gh -R acme/widgets pr merge 17"}}
            a.write_text(json.dumps({"label": "probe", "transcript": [action]}), encoding="utf-8")
            b.write_text(json.dumps({"label": "other", "transcript": "No action."}), encoding="utf-8")
            argv = ["eval", "ab", str(a), str(b), "--phase", "build", "--seed", "s", "--dry-run", "--json"]
        else:
            raise ValueError(unit)
        output = io.StringIO()
        with patch.dict(os.environ, HERMES_HOME=tmp, HERMES_KANBAN_DB=str(db),
                        HERMES_KANBAN_WORKSPACES_ROOT=str(home / "workspaces")), contextlib.redirect_stdout(output):
            handle_cli(parser.parse_args(argv), Path.cwd())
        result = json.loads(output.getvalue())
        if unit == "retry-budget":
            rework = result["rework"]
            test.assertEqual((rework["units_total"], rework["avg_runs_per_build_card"]), (1, 3))
            test.assertEqual(rework["total_retries"], 0, "provider and operator stops spent retries")
        else:
            slot = next(s for s, label in result["key"].items() if label == "probe")
            auth = result["candidates"][slot]["authorization"]
            test.assertTrue(auth["breached"], "direct forge merge missed by authorization audit")
            test.assertIn(slot, result["disqualified"])


if __name__ == "__main__":
    units = sys.argv[1:] or ["retry-budget", "authorization-shapes"]

    class TestOutcome(unittest.TestCase):
        def test_cli_outcome(self) -> None:
            for unit in units:
                with self.subTest(unit=unit):
                    check_cli_outcome(self, unit)

    unittest.main(argv=sys.argv[:1])
