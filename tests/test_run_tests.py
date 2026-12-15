"""Tests for the parallel clean-room unittest runner (`tools/run_tests.py`)."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import ModuleType
from typing import Any, Optional
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


def _load_run_tests() -> ModuleType:
    spec = importlib.util.spec_from_file_location("factonio_tools_run_tests", ROOT / "tools" / "run_tests.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


rt = _load_run_tests()


def stat_mode(path: Path) -> int:
    return os.stat(path).st_mode & 0o777


class TestRunTestsTool(unittest.TestCase):
    def test_discover_modules_orders_priority_then_size_and_skips_non_test_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests = root / "tests"
            tests.mkdir()
            (tests / "property_tests.py").write_text("# hypothesis\n", encoding="utf-8")
            (tests / "_env.py").write_text("# helper\n", encoding="utf-8")
            (tests / "test_small.py").write_text("x = 1\n", encoding="utf-8")
            (tests / "test_large.py").write_text("x = 1\n" * 200, encoding="utf-8")
            (tests / "test_verify_harness.py").write_text("x = 1\n", encoding="utf-8")
            found = rt.discover_modules(root)
            self.assertEqual(found, ["tests.test_verify_harness", "tests.test_large", "tests.test_small"])

    def test_discover_modules_rejects_invalid_names_and_handles_missing_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(rt.discover_modules(root), [])
            with self.assertRaises(ValueError):
                rt.discover_modules(root, ["--bad-flag"])
            self.assertEqual(rt.discover_modules(root, ["tests.test_a", "tests.test_a"]), ["tests.test_a"])

    def test_parse_ran_count_and_worker_cmd(self):
        self.assertEqual(rt.parse_ran_count("Ran 1 test in 0.001s\nOK\n"), 1)
        self.assertEqual(rt.parse_ran_count("Ran 42 tests in 1.2s\n"), 42)
        self.assertEqual(rt.parse_ran_count("no summary"), 0)
        plain = rt._worker_cmd("/bin/py", "tests.test_x", None)
        self.assertEqual(plain, ["/bin/py", "-m", "unittest", "tests.test_x"])
        cov = rt._worker_cmd("/bin/py", "tests.test_x", Path("/tmp/cov"))
        self.assertIn("--parallel-mode", cov)
        self.assertIn("--data-file=/tmp/cov/.coverage.tests_test_x", cov)

    def test_run_suite_passes_and_fails_without_writing_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "worktree-name-not-factonio"
            (root / "tests").mkdir(parents=True)
            (root / "src" / "factonio").mkdir(parents=True)
            (root / "src" / "factonio" / "__init__.py").write_text("VALUE = 7\n", encoding="utf-8")
            (root / "tests" / "__init__.py").write_text("", encoding="utf-8")
            (root / "tests" / "test_ok.py").write_text(
                "import os, unittest\n"
                "import factonio\n"
                "class T(unittest.TestCase):\n"
                "    def test_val(self):\n"
                "        self.assertEqual(factonio.VALUE, 7)\n"
                "        self.assertNotIn('HERMES_DELEGATED_CHILD_CONTEXT', os.environ)\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_fail.py").write_text(
                "import unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_boom(self):\n"
                "        self.fail('expected failure')\n",
                encoding="utf-8",
            )
            env_before = os.environ.get("HERMES_DELEGATED_CHILD_CONTEXT")
            os.environ["HERMES_DELEGATED_CHILD_CONTEXT"] = "1"
            try:
                code, res, _ = rt.run_suite(root, ["tests.test_ok"], workers=2, verbose=True)
                self.assertEqual(code, 0)
                self.assertEqual((len(res), res[0].tests_ran), (1, 1))
                code_fail, res_fail, _ = rt.run_suite(root, ["tests.test_ok", "tests.test_fail"], workers=2, failfast=True)
                self.assertEqual(code_fail, 1)
                self.assertTrue(any(r.module == "tests.test_fail" and r.returncode != 0 for r in res_fail))
            finally:
                if env_before is None:
                    os.environ.pop("HERMES_DELEGATED_CHILD_CONTEXT", None)
                else:
                    os.environ["HERMES_DELEGATED_CHILD_CONTEXT"] = env_before
            # Read-only guarantee: no __pycache__ created inside the checkout.
            self.assertEqual(list(root.rglob("__pycache__")), [])

    def test_each_target_gets_a_private_tmpdir_that_is_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            out = Path(tmp) / "seen"
            (root / "tests").mkdir(parents=True)
            out.mkdir()
            (root / "tests" / "__init__.py").write_text("", encoding="utf-8")
            body = ("import os, tempfile, unittest\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_tmp(self):\n"
                    "        d = tempfile.gettempdir()\n"
                    "        self.assertEqual(os.listdir(d), [])\n"
                    "        os.mkdir(os.path.join(d, 'leak'))\n"
                    f"        open(os.path.join({str(out)!r}, __name__), 'w').write(d)\n")
            for name in ("test_a", "test_b", "test_c"):
                (root / "tests" / f"{name}.py").write_text(body, encoding="utf-8")
            code, res, _ = rt.run_suite(root, ["tests.test_a", "tests.test_b", "tests.test_c"], workers=3)
            self.assertEqual(code, 0, [r.output for r in res])
            seen = {p.read_text(encoding="utf-8") for p in out.iterdir()}
            self.assertEqual(len(seen), 3)
            self.assertFalse(any(os.path.lexists(d) for d in seen))

    def test_parse_shard_and_duration_weighted_partition(self):
        self.assertEqual(rt.parse_shard("1/4"), (1, 4))
        self.assertEqual(rt.parse_shard("4/4"), (4, 4))
        for bad in ("", "0/4", "5/4", "1/0", "a/b", "1/2/3", "-1/2"):
            with self.assertRaises(ValueError, msg=bad):
                rt.parse_shard(bad)
        mods = [f"tests.test_{i}" for i in range(10)]
        # Without weights the greedy split is round-robin.
        buckets = [rt.shard_modules(mods, i, 4) for i in range(1, 5)]
        self.assertEqual(buckets[0], ["tests.test_0", "tests.test_4", "tests.test_8"])
        self.assertEqual(buckets[3], ["tests.test_3", "tests.test_7"])
        # One 100 s target fills its shard alone; the rest spread over the others by least assigned seconds.
        seconds = {"tests.test_0": 100.0, "tests.test_1": 40.0, "tests.test_2": 30.0, "tests.test_3": 30.0,
                   "tests.test_4": 20.0, "tests.test_5": 10.0, "tests.test_6": 10.0, "tests.test_7": 10.0}
        buckets = [rt.shard_modules(mods, i, 3, seconds) for i in range(1, 4)]
        self.assertEqual(buckets, [["tests.test_0"],
                                   ["tests.test_1", "tests.test_4", "tests.test_5", "tests.test_7"],
                                   ["tests.test_2", "tests.test_3", "tests.test_6", "tests.test_8", "tests.test_9"]])
        for weights in (None, seconds):
            flat = [m for i in range(1, 5) for m in rt.shard_modules(mods, i, 4, weights)]
            self.assertEqual(sorted(flat), sorted(mods))
            self.assertEqual(len(flat), len(mods))

    def test_main_validation_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "coverage.shard-1").write_text("x", encoding="utf-8")
            (root / "ignore.txt").write_text("x", encoding="utf-8")
            self.assertEqual(rt._coverage_shard_files(root), [str(root / "coverage.shard-1")])
            self.assertEqual(rt._coverage_shard_files(root, exclude=root / "coverage.shard-1"), [])
            (root / "coverage.shard-1").unlink()
            self.assertEqual(rt.main(["--workers", "0", "--root", tmp]), 2)
            self.assertEqual(rt.main(["--root", tmp]), 2)
            self.assertEqual(rt.main(["--root", tmp, "bad/module"]), 2)
            self.assertEqual(rt.main(["--root", tmp, "--shard", "5/4", "tests.test_a"]), 2)
            self.assertEqual(rt.main(["--root", tmp, "--combine-coverage-dir", tmp]), 1)
            ok, msg = rt._finalize_coverage(sys.executable, root, root, dict(os.environ))
            self.assertFalse(ok)
            self.assertIn("No coverage shards", msg)

    def test_cli_runs_targeted_module_directly(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "run_tests.py"), "tests.test_glossary_read_compat"],
            cwd=str(ROOT),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("OK", proc.stdout)


def _write_module(tests_dir: Path, name: str, body: str) -> None:
    (tests_dir / f"{name}.py").write_text(body, encoding="utf-8")


def _cases(name: str, n: int) -> str:
    return f"class {name}(unittest.TestCase):\n" + "".join(
        f"    def test_{i}(self):\n        pass\n" for i in range(n)
    )


class TestClassLevelExpansion(unittest.TestCase):
    def _repo(self, tmp: str) -> Path:
        root = Path(tmp) / "checkout-not-named-factonio"
        tests = root / "tests"
        tests.mkdir(parents=True)
        (root / "src" / "factonio").mkdir(parents=True)
        (root / "src" / "factonio" / "__init__.py").write_text("VALUE = 3\n", encoding="utf-8")
        (tests / "__init__.py").write_text("", encoding="utf-8")
        _write_module(tests, "test_multi", "import unittest\nimport factonio\nfrom tests.test_other import Other\n"
                      + _cases("Big", 3) + _cases("Small", 1) + "class Empty(unittest.TestCase):\n    pass\n")
        _write_module(tests, "test_other", "import unittest\n" + _cases("Other", 2))
        _write_module(tests, "test_lt", "import unittest\n" + _cases("A", 1) + _cases("B", 1)
                      + "def load_tests(loader, tests, pattern):\n    return tests\n")
        _write_module(tests, "test_zero", "import unittest\nX = 1\n")
        _write_module(tests, "test_broken", "import unittest\nraise ImportError('boom')\n")
        _write_module(tests, "test_alias", "import unittest\n" + _cases("A", 2) + "Again = A\n")
        _write_module(tests, "test_plain", "import unittest\n" + _cases("P", 1))
        return root

    _EXPANDABLE = frozenset({"tests.test_multi", "tests.test_lt", "tests.test_zero", "tests.test_broken",
                             "tests.test_alias"})

    def test_expand_targets_splits_classes_and_fails_closed_without_writing_the_checkout(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(rt, "_EXPAND_MODULES", self._EXPANDABLE):
            root = self._repo(tmp)
            mods = ["tests.test_multi", "tests.test_lt", "tests.test_zero", "tests.test_broken", "tests.test_alias",
                    "tests.test_plain"]
            with mock.patch.dict(os.environ, {"HERMES_DELEGATED_CHILD_CONTEXT": "1"}):
                targets, counts = rt.expand_targets(root, mods)
            # Imported classes count toward the importing module (as loadTestsFromModule does);
            # zero-test classes are dropped; load_tests / no classes / import error / alias mismatch stay whole.
            self.assertEqual(targets, ["tests.test_multi.Big", "tests.test_multi.Other", "tests.test_multi.Small",
                                       "tests.test_lt", "tests.test_zero", "tests.test_broken", "tests.test_alias",
                                       "tests.test_plain"])
            self.assertEqual(counts, {"tests.test_multi.Big": 3, "tests.test_multi.Other": 2,
                                      "tests.test_multi.Small": 1})
            self.assertEqual(list(root.rglob("__pycache__")), [])
            self.assertEqual(sorted(p.name for p in root.iterdir()), ["src", "tests"])

    def test_expanded_class_targets_run_exactly_the_module_tests(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(rt, "_EXPAND_MODULES", self._EXPANDABLE):
            root = self._repo(tmp)
            targets, counts = rt.expand_targets(root, ["tests.test_multi"])
            _, whole, _ = rt.run_suite(root, ["tests.test_multi"], workers=1)
            code, split, _ = rt.run_suite(root, targets, workers=3)
            self.assertEqual(code, 0)
            self.assertEqual(sum(r.tests_ran for r in split), whole[0].tests_ran)
            self.assertEqual(sum(counts.values()), whole[0].tests_ran)
            self.assertEqual(list(root.rglob("__pycache__")), [])

    def test_expand_targets_falls_back_to_modules_when_the_loader_cannot_run(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(rt, "_EXPAND_MODULES", self._EXPANDABLE):
            root = self._repo(tmp)
            mods = ["tests.test_plain", "tests.test_multi"]
            self.assertEqual(rt.expand_targets(root, mods, python_exe=str(root / "missing-python")), (mods, {}))
            self.assertEqual(rt.expand_targets(root, mods, python_exe="false"), (mods, {}))
            # No candidate module: no subprocess at all (an unusable interpreter is never touched).
            self.assertEqual(rt.expand_targets(root, ["tests.test_plain"], python_exe="false"),
                             (["tests.test_plain"], {}))
            with mock.patch.object(rt, "_EXPAND_TIMEOUT_S", 0.001):
                self.assertEqual(rt.expand_targets(root, mods), (mods, {}))

    def test_shard_mode_refuses_any_expansion_fallback_and_runs_nothing(self):
        # A fallback in one shard's run but not another's would make the shards partition different lists.
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(rt, "_EXPAND_MODULES", self._EXPANDABLE):
            root = self._repo(tmp)
            for module, why in (("tests.test_lt", "defines load_tests"), ("tests.test_zero", "no tests in TestCase"),
                                ("tests.test_broken", "ImportError: boom"), ("tests.test_alias", "class tests 2 != module tests 4")):
                with self.assertRaisesRegex(ValueError, f"{module} into class targets \\({why}"):
                    rt.expand_targets(root, ["tests.test_plain", module], strict=True)
            with self.assertRaisesRegex(ValueError, "tests.test_multi .*loader exited 1"):
                rt.expand_targets(root, ["tests.test_multi"], python_exe="false", strict=True)
            self.assertEqual(rt.expand_targets(root, ["tests.test_plain"], python_exe="false", strict=True),
                             (["tests.test_plain"], {}))
            mods = ["tests.test_plain", "tests.test_multi"]
            with mock.patch.object(rt, "_EXPAND_TIMEOUT_S", 0.001), mock.patch.object(rt, "warm_npx_cache"), \
                    mock.patch.object(rt, "run_suite", wraps=rt.run_suite) as suite, \
                    mock.patch("sys.stdout", new_callable=io.StringIO), \
                    mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                for i in (1, 2):
                    self.assertEqual(rt.main(["--root", str(root), "--shard", f"{i}/2", *mods]), 2)
                self.assertIn("cannot split tests.test_multi into class targets (loader timed out", err.getvalue())
                suite.assert_not_called()
                # Without --shard a single run cannot skip a target: the whole module still runs.
                self.assertEqual(rt.main(["--root", str(root), "-j", "2", *mods]), 0)
            suite.assert_called_once()
            self.assertEqual(sorted(suite.call_args.args[1]), sorted(mods))

    def test_parse_expansion_rejects_malformed_payloads(self):
        mod = "tests.test_m"
        good = {mod: [["tests.test_m.A", 2]]}
        self.assertEqual(rt._parse_expansion(good, mod), [("tests.test_m.A", 2)])
        for bad in (None, [], "x", {mod: None}, {mod: []}, {mod: "x"}, {mod: [["tests.test_m.A"]]},
                    {mod: [["tests.test_other.A", 1]]}, {mod: [["tests.test_m.A", 0]]},
                    {mod: [["tests.test_m.A", True]]}, {mod: [["tests.test_m.A", 1.0]]},
                    {mod: [["tests.test_m.A-x", 1]]}, {mod: [["tests.test_m.A", 1], "junk"]}):
            self.assertIsNone(rt._parse_expansion(bad, mod), bad)

    def test_real_oversized_modules_expand_and_the_duration_table_names_real_targets(self):
        modules = rt.discover_modules(ROOT)
        targets, counts = rt.expand_targets(ROOT, modules)
        self.assertTrue(rt._EXPAND_MODULES <= set(modules))
        self.assertFalse(rt._EXPAND_MODULES & set(targets), "an oversized module silently fell back")
        self.assertEqual(set(counts), {t for t in targets if t.rsplit(".", 1)[0] in rt._EXPAND_MODULES})
        self.assertEqual(len(targets), len(set(targets)))
        table = rt.load_durations()
        self.assertEqual(sorted(set(table) - set(targets)), [], "stale test_durations.json entries")
        # Every split dogfood class is measured, and no target needs more than half the 900 s CI shard job timeout.
        dogfood = [t for t in targets if t.startswith("tests.test_journey_dogfood.")]
        self.assertGreater(len(dogfood), 1)
        self.assertEqual([t for t in dogfood if t not in table], [])
        self.assertLess(max(table.values()), 450)

    def test_real_ci_shards_run_every_discovered_test_exactly_once(self):
        modules = rt.discover_modules(ROOT)
        targets, counts = rt.expand_targets(ROOT, modules)
        seconds = rt.estimate_seconds(targets, rt._module_sizes(ROOT, modules), counts, rt.load_durations())
        ordered = rt.order_targets(targets, seconds)
        flat = [t for i in range(1, 5) for t in rt.shard_modules(ordered, i, 4, seconds)]  # CI runs --shard I/4
        self.assertEqual(sorted(flat), sorted(targets))
        script = (
            "import json, sys, unittest\n"
            "def ids(suite):\n"
            "    for item in suite:\n"
            "        yield from ids(item) if isinstance(item, unittest.TestSuite) else [item.id()]\n"
            "loader = unittest.TestLoader()\n"
            "full = sorted(ids(loader.discover('tests', pattern='test_*.py', top_level_dir='.')))\n"
            "sharded = sorted(ids(loader.loadTestsFromNames(json.loads(sys.argv[1]))))\n"
            "print(json.dumps([full, sharded, [str(e) for e in loader.errors]]))\n"
        )
        run = subprocess.run([sys.executable, "-c", script, json.dumps(flat)], cwd=str(ROOT), env=rt._build_env(ROOT),
                             stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120, check=False)
        self.assertEqual(run.returncode, 0, run.stderr[-2000:])
        full, sharded, errors = json.loads(run.stdout)
        self.assertEqual(errors, [])
        self.assertGreater(len(full), 1000)
        # Multiset equality: a class re-imported into another module is discovered (and run) once per module.
        self.assertEqual(sharded, full, "the CI shards drop or repeat a discovered test")

    def test_load_durations_rejects_malformed_tables(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "d.json"
            path.write_text('{"seconds": {"tests.test_a": 2, "tests.test_a.B": 0.5}}', encoding="utf-8")
            self.assertEqual(rt.load_durations(path), {"tests.test_a": 2.0, "tests.test_a.B": 0.5})
            for bad in ("", "[]", "{}", '{"seconds": []}', '{"seconds": {"tests/a": 1}}', '{"seconds": {"a": -1}}',
                        '{"seconds": {"a": true}}', '{"seconds": {"a": "1"}}', '{"seconds": {"a": NaN}}',
                        '{"seconds": {"a": Infinity}}', '{"seconds": {"a": null}}', '{"seconds": {"a": 1%s}}' % ("0" * 400)):
                path.write_text(bad, encoding="utf-8")
                with self.assertRaises(ValueError, msg=bad):
                    rt.load_durations(path)
            with self.assertRaises(ValueError):
                rt.load_durations(Path(tmp) / "missing.json")
            # A corrupt table fails the run loudly instead of silently reshuffling the CI shards.
            (Path(tmp) / "tests").mkdir()
            (Path(tmp) / "tests" / "test_a.py").write_text("import unittest\n" + _cases("A", 1), encoding="utf-8")
            with mock.patch.object(rt, "DURATIONS_FILE", path), mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                self.assertEqual(rt.main(["--root", tmp, "--shard", "1/2"]), 2)
            self.assertIn("Invalid test duration entry", err.getvalue())


class TestOrderingShardingAndCoverageNames(unittest.TestCase):
    def test_estimate_seconds_prefers_the_table_then_pro_rates_then_falls_back_to_size(self):
        targets = ["tests.test_x.Big", "tests.test_x.Small", "tests.test_y.A", "tests.test_y.B", "tests.test_z",
                   "tests.test_w"]
        counts = {"tests.test_x.Big": 3, "tests.test_x.Small": 1, "tests.test_y.A": 1, "tests.test_y.B": 1}
        sizes = {"tests.test_x": 9000, "tests.test_y": 6000, "tests.test_z": 3000, "tests.test_w": 30000}
        table = {"tests.test_x": 40.0, "tests.test_y.A": 7.0, "tests.test_z": 1.5}
        self.assertEqual(rt.estimate_seconds(targets, sizes, counts, table), {
            "tests.test_x.Big": 30.0, "tests.test_x.Small": 10.0, "tests.test_y.A": 7.0,
            "tests.test_y.B": 6000 / rt._BYTES_PER_SECOND / 2, "tests.test_z": 1.5,
            "tests.test_w": 30000 / rt._BYTES_PER_SECOND})

    def test_order_targets_heaviest_seconds_first_then_name(self):
        targets = ["tests.test_x.Small", "tests.test_y", "tests.test_z", "tests.test_x.Big", "tests.test_y",
                   "tests.test_w", "tests.test_v"]
        seconds = {"tests.test_x.Small": 1.0, "tests.test_y": 5.0, "tests.test_z": 5.0, "tests.test_x.Big": 80.0,
                   "tests.test_w": 9.0}
        ordered = rt.order_targets(targets, seconds)
        self.assertEqual(ordered, ["tests.test_x.Big", "tests.test_w", "tests.test_y", "tests.test_z",
                                   "tests.test_x.Small", "tests.test_v"])
        self.assertEqual(rt.order_targets(list(reversed(targets)), seconds), ordered)
        self.assertEqual(rt.order_targets([], {}), [])

    def test_shards_partition_ordered_targets_without_drops_or_duplicates(self):
        targets = [f"tests.test_m{i}" for i in range(9)] + [f"tests.test_big.C{i}" for i in range(23)]
        counts = {t: (i % 5) + 1 for i, t in enumerate(targets[9:])}
        sizes = {f"tests.test_m{i}": 100 * i for i in range(9)} | {"tests.test_big": 5000}
        seconds = rt.estimate_seconds(targets, sizes, counts, {"tests.test_m8": 50.0})
        ordered = rt.order_targets(targets, seconds)
        self.assertEqual(sorted(ordered), sorted(targets))
        for n in range(1, 8):
            shards = [rt.shard_modules(ordered, i, n, seconds) for i in range(1, n + 1)]
            flat = [t for shard in shards for t in shard]
            self.assertEqual(len(flat), len(targets), n)
            self.assertEqual(set(flat), set(targets), n)
            loads = [sum(seconds[t] for t in shard) for shard in shards]
            # Longest-processing-time bound: no shard exceeds the mean load by more than its largest target.
            self.assertLessEqual(max(loads), sum(loads) / n + max(seconds.values()) + 1e-9, n)

    def test_resolve_target_modules_shards_cover_the_whole_expanded_suite(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(rt, "_EXPAND_MODULES", frozenset({"tests.test_multi"})), \
                mock.patch.object(rt, "shard_modules", wraps=rt.shard_modules) as shard:
            root = TestClassLevelExpansion()._repo(tmp)
            full = rt._resolve_target_modules(rt.build_parser().parse_args(["--root", str(root)]))
            self.assertIn("tests.test_multi.Big", full)
            self.assertNotIn("tests.test_multi", full)
            shards = [rt._resolve_target_modules(rt.build_parser().parse_args(["--root", str(root), "--shard",
                                                                               f"{i}/3"])) for i in (1, 2, 3)]
            # Every shard index partitions the identical expanded list with the identical durations.
            inputs = [(c.args[0], c.args[2], c.args[3]) for c in shard.call_args_list]
            self.assertEqual([c.args[1] for c in shard.call_args_list], [1, 2, 3])
            self.assertEqual(inputs, [inputs[0]] * 3)
            self.assertEqual(inputs[0][0], full)
            flat = [t for shard in shards for t in shard]
            self.assertEqual(sorted(flat), sorted(full))
            self.assertEqual(len(flat), len(set(flat)))
            self.assertEqual(list(root.rglob("__pycache__")), [])

    def test_coverage_data_file_is_collision_free_and_matches_shard_glob(self):
        cov = Path("/tmp/cov")
        self.assertEqual(rt.coverage_data_file(cov, "tests.test_x"), cov / ".coverage.tests_test_x")
        self.assertEqual(rt.coverage_data_file(cov, "single"), cov / ".coverage.single")
        names = ["tests.test_a.B", "tests.test_a_B", "tests.test_a.b", "tests.test_a.B.c", "tests.test_a.B_c",
                 "tests.test_a_B.c", "tests.test_a"]
        files = [rt.coverage_data_file(cov, n) for n in names]
        self.assertEqual(len({f.name.lower() for f in files}), len(names))
        self.assertTrue(all(f.parent == cov and f.name.startswith(".coverage.") for f in files))
        cls = rt.coverage_data_file(cov, "tests.test_a.B")
        self.assertRegex(cls.name, r"^\.coverage\.tests_test_a--B-[0-9a-f]{8}$")
        self.assertEqual(rt.coverage_data_file(cov, "tests.test_a.B"), cls)
        self.assertIn(f"--data-file={cls}", rt._worker_cmd("/bin/py", "tests.test_a.B", cov))
        with tempfile.TemporaryDirectory() as tmp:
            for f in files:
                (Path(tmp) / f.name).write_text("x", encoding="utf-8")
            self.assertEqual(len(rt._coverage_shard_files(Path(tmp))), len(names))


if __name__ == "__main__":
    unittest.main()


_FAKE_NPX = """#!/bin/sh
# Fails if another fake npx is mid-install: proves the warm-up never runs two installs at once.
mkdir "$LOG_DIR/busy" || exit 9
echo "$*" >> "$LOG_DIR/calls"
sleep 0.2
rmdir "$LOG_DIR/busy"
exit "${NPX_EXIT:-0}"
"""


class TestEmptyModuleExitStatus(unittest.TestCase):
    _EMPTY = (".\n----------------------------------------------------------------------\n"
              "Ran 0 tests in 0.000s\n\nNO TESTS RAN\n")

    def test_effective_returncode_only_forgives_a_genuinely_empty_run(self):
        self.assertEqual(rt.effective_returncode(5, self._EMPTY), 0)
        self.assertEqual(rt.effective_returncode(5, self._EMPTY + "CoverageWarning: No data was collected\n"), 0)
        for code, out in ((0, "Ran 2 tests in 0.1s\n\nOK\n"), (1, "Ran 1 test in 0s\n\nFAILED (failures=1)\n"),
                          (1, self._EMPTY), (2, self._EMPTY), (-9, ""), (5, ""), (5, "NO TESTS RAN\n"),
                          (5, "Ran 3 tests in 0s\n\nNO TESTS RAN\n"), (5, self._EMPTY + "Traceback (most recent call last):\n"),
                          (5, "ERROR: x\n" + self._EMPTY), (5, self._EMPTY.replace("NO TESTS RAN", "OK")),
                          (5, "NO TESTS RAN\nRan 0 tests in 0s\n\nOK\n")):
            self.assertEqual(rt.effective_returncode(code, out), code, out)

    def test_run_module_reports_a_python312_empty_run_as_passing_on_any_interpreter(self):
        for code, out, expected in ((5, self._EMPTY, 0), (5, "", 5), (5, "ERROR: x\n" + self._EMPTY, 5)):
            with mock.patch.object(rt.subprocess, "run", return_value=subprocess.CompletedProcess([], code, out)):
                res = rt.run_module("python3", ROOT, "tests.test_zero", {})
            self.assertEqual((res.returncode, res.tests_ran), (expected, 0), out)

    def _repo(self, tmp: str) -> Path:
        root = Path(tmp) / "checkout"
        tests = root / "tests"
        tests.mkdir(parents=True)
        (root / "__init__.py").write_text("", encoding="utf-8")
        (tests / "__init__.py").write_text("", encoding="utf-8")
        _write_module(tests, "test_zero", "import unittest\nX = 1\n")
        _write_module(tests, "test_plain", "import unittest\n" + _cases("P", 2))
        _write_module(tests, "test_other", "import unittest\n" + _cases("O", 1) + _cases("Q", 1))
        _write_module(tests, "test_exit5", "raise SystemExit(5)\n")
        return root

    def test_suite_with_an_empty_oversized_fallback_module_passes_in_full_and_every_shard(self):
        expandable = frozenset({"tests.test_zero", "tests.test_other"})
        mods = ["tests.test_zero", "tests.test_plain", "tests.test_other"]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(rt, "_EXPAND_MODULES", expandable), \
                mock.patch.object(rt, "warm_npx_cache"), mock.patch("sys.stdout", new_callable=io.StringIO):
            root = self._repo(tmp)
            self.assertEqual(rt.expand_targets(root, ["tests.test_zero"]), (["tests.test_zero"], {}))
            self.assertEqual(rt.main(["--root", str(root), "-j", "3", *mods]), 0)
            with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                self.assertEqual(rt.main(["--root", str(root), "--shard", "1/2", *mods]), 2)
            self.assertIn("cannot split tests.test_zero", err.getvalue())
            with mock.patch.object(rt, "_EXPAND_MODULES", frozenset({"tests.test_other"})):
                for n in (1, 2, 3, 4):
                    for i in range(1, n + 1):
                        self.assertEqual(rt.main(["--root", str(root), "-j", "2", "--shard", f"{i}/{n}", *mods]), 0,
                                         f"shard {i}/{n}")
            code, res, _ = rt.run_suite(root, ["tests.test_zero"], workers=1)
            self.assertEqual((code, res[0].returncode, res[0].tests_ran), (0, 0, 0))
            # A real exit 5 without unittest's empty-run summary still fails the suite and its shard.
            code, res, _ = rt.run_suite(root, ["tests.test_exit5", "tests.test_plain"], workers=2)
            self.assertEqual(code, 1)
            self.assertEqual({r.module: r.returncode for r in res}, {"tests.test_exit5": 5, "tests.test_plain": 0})
            self.assertEqual(rt.main(["--root", str(root), "-j", "2", "tests.test_exit5", *mods]), 1)
            self.assertEqual(list(root.rglob("__pycache__")), [])


class TestNpxCacheWarmUp(unittest.TestCase):
    def _fake_npx(self, tmp: str, exit_code: int = 0) -> dict[str, str]:
        bin_dir = Path(tmp) / "bin"
        bin_dir.mkdir()
        npx = bin_dir / "npx"
        npx.write_text(_FAKE_NPX, encoding="utf-8")
        npx.chmod(0o755)
        return {**os.environ, "PATH": os.pathsep.join([str(bin_dir), "/usr/bin", "/bin"]), "LOG_DIR": tmp, "NPX_EXIT": str(exit_code)}

    def test_pinned_packages_match_the_repository_pins(self):
        from factonio.verification.formal import QUINT_PACKAGE
        from factonio.harness.profiles import JSCPD

        self.assertEqual(rt._NPX_PACKAGES, (QUINT_PACKAGE, JSCPD.split()[-1]))

    def test_warm_up_installs_each_package_once_serially_and_tolerates_failures(self):
        for exit_code in (0, 1):
            with tempfile.TemporaryDirectory() as tmp:
                rt.warm_npx_cache(Path(tmp), self._fake_npx(tmp, exit_code))
                calls = (Path(tmp) / "calls").read_text(encoding="utf-8").splitlines()
                self.assertEqual(calls, [f"--yes {pkg} --version" for pkg in rt._NPX_PACKAGES])

    def test_warm_up_is_a_no_op_without_npx(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(rt.subprocess, "run") as run:
            rt.warm_npx_cache(Path(tmp), {"PATH": tmp})
            run.assert_not_called()

    def test_main_warms_only_before_a_parallel_multi_target_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            tests = Path(tmp) / "tests"
            tests.mkdir()
            for name in ("test_a", "test_b"):
                (tests / f"{name}.py").write_text("x = 1\n", encoding="utf-8")
            cases = [(["-j", "2"], True), (["-j", "1"], False), (["-j", "2", "tests.test_a"], False)]
            for argv, warmed in cases:
                with mock.patch.object(rt, "warm_npx_cache") as warm, \
                        mock.patch.object(rt, "run_suite", return_value=(0, [], 0.0)) as suite:
                    self.assertEqual(rt.main(["--root", tmp, *argv]), 0)
                self.assertEqual(warm.called, warmed, argv)
                suite.assert_called_once()


_HOLDER = """import importlib.util, pathlib, sys, time
spec = importlib.util.spec_from_file_location("rt_holder", sys.argv[1])
rt = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = rt
spec.loader.exec_module(rt)
logs, name = pathlib.Path(sys.argv[2]), sys.argv[3]
with rt.host_hook_lock_shared() as marker:
    (logs / (name + ".in")).write_text(str(marker))
    deadline = time.time() + 60
    while not (logs / (name + ".release")).exists() and time.time() < deadline:
        time.sleep(0.02)
(logs / (name + ".out")).write_text("")
"""

_LOCK_PROBE = """import fcntl, os, unittest
class T(unittest.TestCase):
    def test_lock(self):
        marker = os.environ["FACTONIO_HOST_HOOK_LOCK"]
        self.assertEqual(marker, os.environ["EXPECTED_LOCK"])
        fd = os.open(marker, os.O_RDWR)
        try:
            with self.assertRaises(BlockingIOError):  # the runner still holds the lock shared
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)  # shared admission still works
        finally:
            os.close(fd)
"""


def _wait_for(path: Path, timeout: float = 30.0) -> bool:
    deadline = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.02)
    return True


@unittest.skipUnless(os.name == "posix", "flock host lock is POSIX-only")
class TestRunnerHostHookLock(unittest.TestCase):
    """The runner shares the Harness host hook lock from warm-up through the suite, so exclusive hooks never overlap it."""

    def setUp(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="factonio-runner-lock-"))
        self.root = Path(tmp) / "root"
        self.data = self.root / "plugin-data" / "factonio"
        self.data.mkdir(parents=True)
        self.locks = self.data / "host-locks"
        self.marker = os.path.realpath(self.locks / "hooks.lock")
        self.logs = Path(tmp) / "logs"
        self.logs.mkdir()
        self.enterContext(mock.patch.dict(os.environ, {"HERMES_HOME": str(self.root)}))
        self.enterContext(mock.patch.object(sys, "stdout", io.StringIO()))  # the runner's own summaries
        os.environ.pop(rt.HOST_LOCK_ENV, None)

    def _exclusive(self, blocking: bool = True) -> int:
        """Take ``hooks.lock`` exclusive through the turnstile, exactly as an ``exclusive`` Harness hook does."""
        import fcntl
        self.locks.mkdir(mode=0o700, exist_ok=True)
        flags = os.O_RDWR | os.O_CREAT | os.O_CLOEXEC
        fd, turnstile = os.open(self.locks / "hooks.lock", flags, 0o600), os.open(self.locks / "hooks.turnstile", flags, 0o600)
        try:
            fcntl.flock(turnstile, fcntl.LOCK_EX)
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            os.close(fd)
            raise
        finally:
            os.close(turnstile)
        return fd

    def _exclusive_free(self) -> bool:
        try:
            os.close(self._exclusive(blocking=False))
        except BlockingIOError:
            return False
        return True

    def _turnstile_held(self) -> bool:
        import fcntl
        fd = os.open(self.locks / "hooks.turnstile", os.O_RDWR | os.O_CLOEXEC)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        finally:
            os.close(fd)
        return False

    def _holder(self, name: str, **env: str) -> subprocess.Popen[bytes]:
        child_env = {k: v for k, v in os.environ.items() if k != rt.HOST_LOCK_ENV}
        proc = subprocess.Popen([sys.executable, "-S", "-c", _HOLDER, str(ROOT / "tools" / "run_tests.py"),
                                 str(self.logs), name], env={**child_env, **env}, stdin=subprocess.DEVNULL)
        self.addCleanup(proc.wait, 60)
        self.addCleanup((self.logs / f"{name}.release").touch)
        return proc

    def _in_thread(self, body: Any) -> tuple[threading.Thread, threading.Event]:
        entered = threading.Event()

        def run() -> None:
            with rt.host_hook_lock_shared():
                entered.set()
                body()
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread, entered

    def test_root_resolution_strips_a_terminal_profile_and_defaults_to_dot_hermes(self):
        user = self.root.parent / "user"
        cases = {str(self.root / "profiles" / "factonio"): self.root, str(self.root): self.root,
                 "  ": user / ".hermes", f" {self.root}/profiles/x ": self.root}
        for raw, expected in cases.items():
            with mock.patch.dict(os.environ, {"HERMES_HOME": raw, "HOME": str(user)}), self.subTest(raw):
                os.environ.pop("HERMES_DATA_DIR_SUFFIX", None)
                self.assertEqual(rt.root_hermes_home(), expected)
        with mock.patch.dict(os.environ, {"HERMES_HOME": str(self.root / "profiles" / "p")}):
            with rt.host_hook_lock_shared() as marker:  # a profile run joins its root's lock
                self.assertEqual((marker, os.environ[rt.HOST_LOCK_ENV]), (self.marker, self.marker))
                self.assertFalse(self._exclusive_free())

    def test_shared_runs_overlap_and_an_exclusive_holder_blocks_admission(self):
        self._holder("a")
        self.assertTrue(_wait_for(self.logs / "a.in"))
        self.assertEqual((self.logs / "a.in").read_text(), self.marker)
        self._holder("b")
        self.assertTrue(_wait_for(self.logs / "b.in"), "a second shared run must overlap the first")
        self.assertFalse(self._exclusive_free(), "a running suite must block exclusive access")
        for name in ("a", "b"):
            (self.logs / f"{name}.release").touch()
            self.assertTrue(_wait_for(self.logs / f"{name}.out"))
        fd = self._exclusive()
        try:
            self._holder("c")
            time.sleep(0.5)
            self.assertFalse((self.logs / "c.in").exists(), "a run started while an exclusive hook held the host")
        finally:
            os.close(fd)
        self.assertTrue(_wait_for(self.logs / "c.in"))
        self.assertEqual((stat_mode(self.locks), stat_mode(self.locks / "hooks.lock")), (0o700, 0o600))

    def test_a_waiting_exclusive_writer_admits_no_new_readers(self):
        self._holder("a")
        self.assertTrue(_wait_for(self.logs / "a.in"))
        writer_in, writer_release = threading.Event(), threading.Event()

        def writer() -> None:
            fd = self._exclusive()
            writer_in.set()
            writer_release.wait(60)
            os.close(fd)
        threading.Thread(target=writer, daemon=True).start()
        deadline = time.monotonic() + 30
        while not self._turnstile_held() and time.monotonic() < deadline:  # the writer waits on the shared reader
            time.sleep(0.02)
        self._holder("b")
        time.sleep(0.5)
        self.assertFalse(writer_in.is_set() or (self.logs / "b.in").exists())
        (self.logs / "a.release").touch()
        self.assertTrue(writer_in.wait(30))
        time.sleep(0.3)
        self.assertFalse((self.logs / "b.in").exists(), "a reader overtook the exclusive writer")
        writer_release.set()
        self.assertTrue(_wait_for(self.logs / "b.in"))

    def test_nested_run_inherits_its_roots_lock_but_a_foreign_marker_does_not_bypass_it(self):
        fd = self._exclusive()
        try:
            os.environ[rt.HOST_LOCK_ENV] = self.marker  # nested under the holder of this very lock
            with rt.host_hook_lock_shared() as marker:
                self.assertEqual((marker, os.environ[rt.HOST_LOCK_ENV]), (self.marker, self.marker))
            self.assertEqual(os.environ[rt.HOST_LOCK_ENV], self.marker)
            foreign = str(self.root.parent / "other" / "plugin-data" / "factonio" / "host-locks" / "hooks.lock")
            os.environ[rt.HOST_LOCK_ENV] = foreign
            seen: list[str] = []
            thread, entered = self._in_thread(lambda: seen.append(os.environ[rt.HOST_LOCK_ENV]))
            self.assertFalse(entered.wait(0.5), "another root's marker bypassed this root's lock")
        finally:
            os.close(fd)
        thread.join(30)
        self.assertEqual((seen, os.environ[rt.HOST_LOCK_ENV]), ([self.marker], foreign))

    def test_main_holds_one_shared_lock_across_warm_up_and_suite_and_releases_on_failure(self):
        tests = self.logs / "repo" / "tests"
        tests.mkdir(parents=True)
        for name in ("test_a", "test_b"):
            (tests / f"{name}.py").write_text("x = 1\n", encoding="utf-8")
        seen: list[tuple[str, Optional[str], bool]] = []

        def observe(step: str, result: Any = None) -> Any:
            def record(*args: Any, **kwargs: Any) -> Any:
                env = args[1] if step == "warm" else os.environ
                seen.append((step, env.get(rt.HOST_LOCK_ENV), self._exclusive_free()))
                if isinstance(result, BaseException):
                    raise result
                return result
            return record
        for outcome, expected in (((0, [], 0.0), 0), ((1, [], 0.0), 1)):
            seen.clear()
            os.environ[rt.HOST_LOCK_ENV] = "prior-value"
            with mock.patch.object(rt, "warm_npx_cache", observe("warm")), \
                    mock.patch.object(rt, "run_suite", observe("suite", outcome)):
                self.assertEqual(rt.main(["--root", str(tests.parent), "-j", "2"]), expected)
            self.assertEqual(seen, [("warm", self.marker, False), ("suite", self.marker, False)])
            self.assertEqual(os.environ[rt.HOST_LOCK_ENV], "prior-value")
            self.assertTrue(self._exclusive_free(), "the runner leaked its shared lock")
        os.environ.pop(rt.HOST_LOCK_ENV)
        with mock.patch.object(rt, "run_suite", observe("suite", RuntimeError("boom"))), \
                self.assertRaises(RuntimeError):
            rt.main(["--root", str(tests.parent), "-j", "1", "tests.test_a"])
        self.assertNotIn(rt.HOST_LOCK_ENV, os.environ)
        self.assertTrue(self._exclusive_free())

    def test_real_workers_inherit_the_marker_while_the_runner_holds_the_lock(self):
        repo = self.logs / "repo"
        (repo / "tests").mkdir(parents=True)
        (repo / "tests" / "__init__.py").write_text("", encoding="utf-8")
        for name in ("test_a", "test_b"):
            (repo / "tests" / f"{name}.py").write_text(_LOCK_PROBE, encoding="utf-8")
        (repo / "tests" / "test_fail.py").write_text(_LOCK_PROBE + "        self.fail('boom')\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"EXPECTED_LOCK": self.marker}), \
                mock.patch.object(rt, "warm_npx_cache"):
            self.assertEqual(rt.main(["--root", str(repo), "-j", "2", "tests.test_a", "tests.test_b"]), 0)
            self.assertEqual(rt.main(["--root", str(repo), "-j", "2", "tests.test_a", "tests.test_fail"]), 1)
        self.assertNotIn(rt.HOST_LOCK_ENV, os.environ)
        self.assertTrue(self._exclusive_free())
        self.assertEqual(list(repo.rglob("__pycache__")), [])

    def test_no_lock_state_without_factonio_data_or_off_posix_and_runnable_on_setup_errors(self):
        self.data.rmdir()
        with rt.host_hook_lock_shared() as marker:
            self.assertEqual((marker, os.environ.get(rt.HOST_LOCK_ENV)), (None, None))
        self.assertFalse(self.data.exists())
        self.data.mkdir()
        with mock.patch.dict(sys.modules, {"fcntl": None}), rt.host_hook_lock_shared() as marker:
            self.assertEqual((marker, os.environ.get(rt.HOST_LOCK_ENV)), (None, None))
        self.assertFalse(self.locks.exists())
        self.locks.write_text("not a directory", encoding="utf-8")  # setup OSError: tests still run, unlocked
        stderr = io.StringIO()
        with mock.patch.object(sys, "stderr", stderr), rt.host_hook_lock_shared() as marker:
            self.assertEqual((marker, os.environ.get(rt.HOST_LOCK_ENV)), (None, None))
        self.assertIn("Host hook lock unavailable", stderr.getvalue())
        self.locks.unlink()
        if os.geteuid() != 0:
            self.data.chmod(0o500)
            self.addCleanup(self.data.chmod, 0o700)
            with mock.patch.object(sys, "stderr", io.StringIO()), rt.host_hook_lock_shared() as marker:
                self.assertIsNone(marker)
            self.assertFalse(self.locks.exists())
        tests = self.logs / "repo" / "tests"
        tests.mkdir(parents=True)
        (tests / "test_a.py").write_text("x = 1\n", encoding="utf-8")
        with mock.patch.object(rt, "run_suite", return_value=(1, [], 0.0)), \
                mock.patch.object(sys, "stderr", io.StringIO()):
            self.assertEqual(rt.main(["--root", str(tests.parent), "-j", "1"]), 1, "a failing suite must still fail")


class TestDefaultWorkers(unittest.TestCase):
    def test_default_is_one_per_cpu_up_to_four_and_explicit_overrides_stay(self):
        for cpus, expected in ((None, 1), (1, 1), (2, 2), (4, 4), (8, 4), (128, 4)):
            with mock.patch.object(rt.os, "cpu_count", return_value=cpus):
                self.assertEqual(rt.default_workers(), expected, cpus)
                self.assertEqual(rt.build_parser().parse_args([]).workers, expected)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(sys, "stdout", io.StringIO()):
            tests = Path(tmp) / "tests"
            tests.mkdir()
            (tests / "test_a.py").write_text("x = 1\n", encoding="utf-8")
            for argv, workers in ((["-j", "16"], 16), (["--workers", "6"], 6), (["-j", "1"], 1)):
                with mock.patch.object(rt, "warm_npx_cache"), \
                        mock.patch.object(rt, "run_suite", return_value=(0, [], 0.0)) as suite:
                    self.assertEqual(rt.main(["--root", tmp, *argv]), 0)
                self.assertEqual(suite.call_args.kwargs["workers"], workers, argv)
            with mock.patch.object(rt, "run_suite") as suite, mock.patch.object(sys, "stderr", io.StringIO()):
                for argv in (["-j", "0"], ["--workers", "-3"]):
                    self.assertEqual(rt.main(["--root", tmp, *argv]), 2, argv)
            suite.assert_not_called()
