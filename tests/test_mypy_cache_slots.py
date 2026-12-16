"""Concurrent Mechanical Verification of two revisions must not mix incremental cache entries."""

from __future__ import annotations

import json
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from tests._env import PLUGIN_ROOT, isolated_hermes_home
from tests._harness_fixtures import _commit_all, _harnessed_repo, approve_test_repo

if str(PLUGIN_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from factonio.harness import run_mechanical_verify_local


# A deterministic cache writer: store one module's tree-specific value at the same
# relative key, then read it back only after BOTH hooks have finished writing.
_HOOK = """
import json, os, sys, time
from pathlib import Path

out = Path(sys.argv[1])
revision = Path('revision.py').read_text().strip()
cache = Path(os.environ['MYPY_CACHE_DIR'])
entry = cache / 'revision.data'
if (out / 'replay').exists():
    (out / 'warm').write_text(entry.read_text())
else:
    entry.write_text(revision)
    (out / (revision + '.ready')).touch()
    deadline = time.monotonic() + 15
    while not all((out / (r + '.ready')).exists() for r in ('A', 'B')):
        if time.monotonic() >= deadline:
            raise RuntimeError('the two verification hooks did not overlap')
        time.sleep(0.02)
    (out / revision).write_text(json.dumps([entry.read_text(), str(cache), os.environ['RUFF_CACHE_DIR']]))
"""


class TestMypyCacheSlots(unittest.TestCase):
    def test_distinct_revisions_cannot_overwrite_each_others_warm_cache(self) -> None:
        with isolated_hermes_home() as home:
            repo = _harnessed_repo(home)
            manifest = repo / ".factonio" / "harness.json"
            data = json.loads(manifest.read_text())
            data["hooks"] = [{"name": "typecheck", "kind": "static_check", "optional": False,
                              "command": [sys.executable, "-c", _HOOK, str(home)]}]
            manifest.write_text(json.dumps(data))
            heads = []
            for revision in ("A", "B"):
                (repo / "revision.py").write_text(revision + "\n")
                heads.append(_commit_all(repo, revision))
            approve_test_repo(repo)

            def verify(head: str) -> None:
                result = run_mechanical_verify_local(str(repo), head_sha=head, base_ref=head)
                self.assertEqual(result["mechanical_checks"]["status"], "pass", result["public_errors"])

            with ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(verify, heads))
            a, b = [json.loads((home / r).read_text()) for r in ("A", "B")]
            self.assertEqual([a[0], b[0]], ["A", "B"], "cross-tree mypy cache contamination")
            self.assertNotEqual(a[1], b[1])
            self.assertEqual(a[2], b[2], "Ruff still shares the repository cache")
            slots = {Path(p).name: value for value, p, _ in (a, b)}
            self.assertEqual(set(slots), {"slot-0", "slot-1"})
            (home / "replay").touch()
            verify(heads[0] if slots["slot-0"] == "A" else heads[1])
            self.assertEqual((home / "warm").read_text(), slots["slot-0"])


if __name__ == "__main__":
    unittest.main()
