"""Regression: Merge Gate (post-publication) acceptance criteria must not deadlock local-first delivery.

Under ``publish_policy: ask`` a Behavior Check whose only unverified criteria need a published Change (forge checks,
review state) records them as structured ``deferred_criteria`` on its Verdict. Then:

* a passing local round that defers them publishes;
* a later passing round at the same SHA supersedes an earlier Behavior Check that was ``inconclusive`` *only* because
  of deferred criteria (``inconclusive_cause: "deferred_criteria"``), and nothing else: a reject, an unstructured or
  other-cause inconclusive keeps refusing;
* the published Change lands only when the Merge Gate reports at least one passing check and no failed or pending
  check at the exact head; a malformed deferral refuses landing (fail closed).

Public boundary: ``factonio.repos.publish_pr`` / ``factonio.repos.merge_pr`` (the domain entrypoints behind
``hermes factonio publish-change`` / ``land-change``), with fake ``gh`` and real git.

Run from the repository root: ``python3 <this file>`` (it puts the checkout on ``sys.path``); intended repo
destination: ``tests/test_post_publication_criteria.py``.
"""

from __future__ import annotations

import os
import sys
import time
import unittest
from pathlib import Path
from typing import Any, Optional
from unittest import mock

_ROOT = Path(os.environ.get("FACTONIO_REPO_ROOT") or os.getcwd()).resolve()
for _p in (str(_ROOT / "src"), str(_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._env import isolated_hermes_home  # noqa: E402
from tests._mechanical_verify import start_legacy_gate_stub, stop_legacy_gate_stub  # noqa: E402
from tests._repo_fixtures import (  # noqa: E402
    Gh, PublishFixture, PublishGh, _check, _complete, _git_env, _pr_node, known_workstream,
)

setUpModule, tearDownModule = start_legacy_gate_stub, stop_legacy_gate_stub

REPO = "acme/sample"
BRANCH = "feat/x"
PR = 42
CI_CRITERION = "The GitHub Actions ci.yml run on the published head concludes success."
DEFERRED = [{"kind": "forge_checks", "criterion": CI_CRITERION}]


def _card(kind: str, sha: str, verdict: Optional[str], **meta: Any) -> str:
    """One done local-target Verification card (``kind`` code / behavior) at ``sha`` with run ``metadata``."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing

    known_workstream("t-pub")
    body = f"- Repository: `{REPO}`\n- Local branch target: `{BRANCH}` (base=`main`, head=`{sha}`)\n"
    with connect_closing() as conn:
        task_id = kb.create_task(conn, title=f"[verify:{kind}] {REPO}@{BRANCH}", body=body, assignee="factonio",
                                 tenant="t-pub", skills=[f"factonio:verify-{kind}"])
    _complete(task_id, verdict, phase=f"verify-{kind}", head_sha=sha, **meta)
    return task_id


def _round(sha: str, behavior_verdict: str, **behavior_meta: Any) -> list[str]:
    """A local round: a passing Code Check plus a Behavior Check with ``behavior_verdict`` / metadata."""
    return [_card("code", sha, "pass"), _card("behavior", sha, behavior_verdict, **behavior_meta)]


def _next_second() -> None:
    """Kanban ``created_at`` has one-second resolution; a later round must be strictly newer."""
    time.sleep(1.1)


class PostPublicationCriteria(unittest.TestCase):
    def _publish(self, fx: PublishFixture) -> dict[str, Any]:
        from factonio import repos

        with mock.patch("factonio.repos._run_gh", PublishGh(head=fx.sha, number=PR)):
            return repos.publish_pr(REPO, BRANCH, expected_head_sha=fx.sha, title="Add x", body="## Why\nbecause\n",
                                    workstream="t-pub", card_id="t_card", publish_policy="ask",
                                    approved_head_sha=fx.sha)

    def _land(self, fx: PublishFixture, contexts: list, rollup: Optional[str]) -> tuple[dict[str, Any], Gh]:
        from factonio import repos

        node = _pr_node(PR, head_branch=BRANCH, head_sha=fx.sha, contexts=contexts, rollup_state=rollup)
        gh = Gh({PR: node}, views={PR: {"state": "MERGED", "mergedAt": "2026-12-14T12:00:00Z", "baseRefName": "main"}})
        with mock.patch("factonio.repos._run_gh", gh):
            res = repos.merge_pr(REPO, PR, expected_head_sha=fx.sha, check_trunk_drift=False, workstream="t-pub",
                                 merge_policy="ask", approved_head_sha=fx.sha)
        return res, gh

    @staticmethod
    def _merged(gh: Gh) -> bool:
        return any(c[:2] == ["pr", "merge"] for c in gh.calls)

    def test_deferred_only_round_publishes_and_lands_only_on_reported_green_checks(self):
        with isolated_hermes_home() as home, _git_env():
            fx = PublishFixture(home, verified_base=None)
            _round(fx.sha, "pass", deferred_criteria=DEFERRED)
            res = self._publish(fx)
            self.assertTrue(res.get("ok") and res.get("published"), res)

            for name, contexts, rollup in (("no checks reported yet", [], None),
                                           ("checks still pending", [_check("ci", None, "IN_PROGRESS")], "PENDING")):
                with self.subTest(name):
                    res, gh = self._land(fx, contexts, rollup)
                    self.assertFalse(self._merged(gh), f"{name}: landed without the deferred forge_checks evidence")
                    self.assertEqual((res.get("merged"), res.get("refused")), (False, True), res)
                    if not contexts:  # the gate alone is green here: the refusal must name the deferred evidence
                        self.assertIn("forge_checks", str(res.get("error")), res)

            res, gh = self._land(fx, [_check("ci")], "SUCCESS")
            self.assertTrue(self._merged(gh) and res.get("merged"), res)

    def test_malformed_deferral_refuses_landing(self):
        with isolated_hermes_home() as home, _git_env():
            fx = PublishFixture(home, verified_base=None)
            _round(fx.sha, "pass", deferred_criteria=[{"kind": "deploy_preview", "criterion": "Preview is live."}])
            self.assertTrue(self._publish(fx).get("published"))
            res, gh = self._land(fx, [_check("ci")], "SUCCESS")
            self.assertFalse(self._merged(gh), "an out-of-vocabulary deferral landed")
            self.assertEqual((res.get("merged"), res.get("refused")), (False, True), res)

    def test_later_pass_supersedes_only_a_deferral_only_inconclusive(self):
        with isolated_hermes_home() as home, _git_env():
            fx = PublishFixture(home, verified_base=None)
            _round(fx.sha, "inconclusive", deferred_criteria=DEFERRED, inconclusive_cause="deferred_criteria")
            _next_second()
            _round(fx.sha, "pass", deferred_criteria=DEFERRED)
            res = self._publish(fx)
            self.assertTrue(res.get("ok") and res.get("published"), res)

    def test_reject_or_other_inconclusive_is_never_superseded(self):
        cases = {
            "reject": ("reject", {"deferred_criteria": DEFERRED, "inconclusive_cause": "deferred_criteria"}),
            "unstructured inconclusive": ("inconclusive", {}),
            "other cause": ("inconclusive", {"deferred_criteria": DEFERRED, "inconclusive_cause": "other"}),
            "cause without deferral": ("inconclusive", {"inconclusive_cause": "deferred_criteria"}),
        }
        for name, (verdict, meta) in cases.items():
            with self.subTest(name), isolated_hermes_home() as home, _git_env():
                fx = PublishFixture(home, verified_base=None)
                _round(fx.sha, verdict, **meta)
                _next_second()
                _round(fx.sha, "pass", deferred_criteria=DEFERRED)
                res = self._publish(fx)
                self.assertEqual((res.get("published"), res.get("check")), (False, "local_verification"), res)

    def test_later_pass_must_still_defer_what_the_inconclusive_deferred(self):
        with isolated_hermes_home() as home, _git_env():
            fx = PublishFixture(home, verified_base=None)
            _round(fx.sha, "inconclusive", deferred_criteria=DEFERRED, inconclusive_cause="deferred_criteria")
            _next_second()
            _round(fx.sha, "pass")  # drops the deferral: it would never be enforced at landing
            res = self._publish(fx)
            self.assertEqual((res.get("published"), res.get("check")), (False, "local_verification"), res)


if __name__ == "__main__":
    unittest.main()
