"""GitHub Change gate GraphQL query: retry policy, transient/fatal error classification, and connection helpers."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Any, Optional

from .git_ops import gh_api_args, gh_call_kwargs

# Patch seams (`factonio.repos._run_gh`, ...) resolve through the package facade at call time.
_facade = sys.modules[__package__]


PR_GATE_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $threadsCursor: String, $contextsCursor: String) {
  repository(owner: $owner, name: $name) {
    defaultBranchRef { name }
    pullRequest(number: $number) {
      number
      url
      title
      state
      isDraft
      headRefName
      headRefOid
      baseRefName
      mergeable
      mergeStateStatus
      reviewDecision
      reviewThreads(first: 100, after: $threadsCursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          isResolved
          path
          line
          originalLine
          comments(first: 1) { nodes { databaseId author { login __typename } body createdAt } }
        }
      }
      commits(last: 1) {
        nodes {
          commit {
            oid
            statusCheckRollup {
              state
              contexts(first: 100, after: $contextsCursor) {
                pageInfo { hasNextPage endCursor }
                nodes {
                  __typename
                  ... on CheckRun {
                    name status conclusion startedAt completedAt detailsUrl databaseId
                    checkSuite { app { databaseId } workflowRun { workflow { databaseId } } }
                  }
                  ... on StatusContext { context state targetUrl }
                }
              }
            }
          }
        }
      }
      commitHistory: commits(last: 50) { nodes { commit { oid statusCheckRollup { state } } } }
    }
  }
}
"""

PR_GATE_MAX_PAGES = 20


@dataclass(frozen=True)
class GraphQLRetryPolicy:
    """Bounded retry for retryable PR gate GraphQL failures with capped exponential backoff."""

    max_attempts: int = 3
    base_delay_s: float = 0.25
    max_delay_s: float = 4.0

    def delay(self, attempt: int) -> float:
        """Sleep before retry number ``attempt`` (1-based): ``base * 2**(attempt-1)``, capped."""
        return min(self.max_delay_s, self.base_delay_s * (2 ** max(0, attempt - 1)))


GRAPHQL_RETRY = GraphQLRetryPolicy()
graphql_sleep_default = time.sleep

_GRAPHQL_RATE_LIMIT_MARKERS = (
    "rate limit", "rate-limit", "ratelimit", "rate_limited", "http 429", "too many requests", "abuse detection",
)
_GRAPHQL_FATAL_MARKERS = (
    "not found", "could not resolve", "http 401", "http 403", "bad credentials", "no auth", "not logged",
    "gh auth login", "authentication", "unauthorized", "forbidden", "resource not accessible",
    "doesn't exist on type", "does not exist on type", "parse error", "syntax error", "argument",
    "variable", "undefinedfield", "validation",
)
_GRAPHQL_TRANSIENT_MARKERS = (
    "http 500", "http 502", "http 503", "http 504", "bad gateway", "service unavailable", "gateway timeout",
    "internal server error", "timeout", "timed out", "deadline exceeded", "connection", "network", "eof",
    "tls", "handshake", "temporarily", "try again", "something went wrong", "invalid json",
    "unexpected end", "broken pipe", "no such host", "dial tcp", "i/o", "reset by peer", "unreachable",
)


class GateQueryError(RuntimeError):
    """A `gh api graphql` PR gate query failed (exit code, JSON, GraphQL errors, or missing PR)."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


def as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _is_retryable_graphql_error(message: Any) -> bool:
    """True for transient transport/5xx/rate-limit/invalid-JSON failures; False for not-found/auth/validation."""
    text = str(message or "").lower()
    if not text:
        return False
    if any(m in text for m in _GRAPHQL_RATE_LIMIT_MARKERS):
        return True
    if any(m in text for m in _GRAPHQL_FATAL_MARKERS):
        return False
    return any(m in text for m in _GRAPHQL_TRANSIENT_MARKERS)


def _build_gate_graphql_args(full_repo: str, pr_number: int, cursors: dict[str, Optional[str]]) -> list[str]:
    owner, name = full_repo.split("/", 1)
    args = [
        "api", "graphql",
        "-f", f"query={PR_GATE_QUERY}",
        "-f", f"owner={owner}",
        "-f", f"name={name}",
        "-F", f"number={int(pr_number)}",
    ]
    for key, value in cursors.items():
        if value:
            args.extend(["-f", f"{key}={value}"])
    return args


def _run_gate_graphql(args: list[str], host: Optional[str] = None) -> subprocess.CompletedProcess[str]:
    try:
        return _facade._run_gh(gh_api_args(args, host), **gh_call_kwargs(host))
    except FileNotFoundError as exc:
        raise GateQueryError(f"gh api graphql failed: {exc}") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise GateQueryError(f"gh api graphql failed: {exc}", retryable=True) from exc


def _graphql_errors_exception(errors: Any) -> GateQueryError:
    msgs = [str(e.get("message") or e) if isinstance(e, dict) else str(e) for e in errors]
    types = " ".join(str(e.get("type") or "") for e in errors if isinstance(e, dict)).lower()
    message = "GraphQL error: " + "; ".join(msgs)
    retryable = "rate_limited" in types or any(m in message.lower() for m in _GRAPHQL_RATE_LIMIT_MARKERS)
    return GateQueryError(message, retryable=retryable)


def _parse_gate_graphql_payload(proc: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    if proc.returncode != 0:
        message = (proc.stderr or proc.stdout or f"gh exit {proc.returncode}").strip()
        raise GateQueryError(message, retryable=_is_retryable_graphql_error(message))
    try:
        payload = json.loads(proc.stdout or "")
    except ValueError as exc:
        raise GateQueryError(f"gh api graphql returned invalid JSON: {exc}", retryable=True) from exc
    if not isinstance(payload, dict):
        raise GateQueryError("gh api graphql returned an unexpected payload", retryable=True)
    errors = payload.get("errors")
    if errors:
        raise _graphql_errors_exception(errors)
    return payload


def _extract_pr_node(payload: dict[str, Any], full_repo: str, pr_number: int) -> dict[str, Any]:
    data = as_dict(payload.get("data"))
    repo_node = as_dict(data.get("repository"))
    pr = repo_node.get("pullRequest")
    if not isinstance(pr, dict):
        raise GateQueryError(f"Pull request #{int(pr_number)} not found in {full_repo}")
    default_ref = repo_node.get("defaultBranchRef")
    if isinstance(default_ref, dict) and default_ref.get("name"):
        pr = {**pr, "_default_branch": str(default_ref["name"])}
    return pr


def _gate_graphql_once(
    full_repo: str, pr_number: int, cursors: dict[str, Optional[str]], host: Optional[str] = None,
) -> dict[str, Any]:
    proc = _run_gate_graphql(_build_gate_graphql_args(full_repo, pr_number, cursors), host)
    return _extract_pr_node(_parse_gate_graphql_payload(proc), full_repo, pr_number)


def gate_graphql(
    full_repo: str,
    pr_number: int,
    *,
    max_attempts: Optional[int] = None,
    sleep_fn: Optional[Any] = None,
    host: Optional[str] = None,
    **cursors: Optional[str],
) -> dict[str, Any]:
    """Run one PR gate GraphQL page and return the `pullRequest` node (``host``: GitHub Enterprise, else github.com).

    Retryable failures (transport/timeouts, 429/5xx/rate limits, invalid JSON) are retried with capped
    exponential backoff (``GRAPHQL_RETRY.base_delay_s`` doubling up to ``max_delay_s``) for at most
    ``max_attempts`` (default ``GRAPHQL_RETRY.max_attempts``) attempts; not-found, auth and GraphQL validation
    errors fail fast on the first attempt.
    """
    attempts = max(1, int(max_attempts if max_attempts is not None else GRAPHQL_RETRY.max_attempts))
    sleep = sleep_fn if sleep_fn is not None else _facade._graphql_sleep
    attempt = 1
    while True:
        try:
            return _gate_graphql_once(full_repo, pr_number, cursors, host)
        except GateQueryError as exc:
            if not exc.retryable or attempt >= attempts:
                raise
            sleep(GRAPHQL_RETRY.delay(attempt))
            attempt += 1


def connection(node: Any) -> tuple[list[Any], bool, Optional[str]]:
    if not isinstance(node, dict):
        return [], False, None
    nodes = [n for n in (node.get("nodes") or []) if n is not None]
    info = as_dict(node.get("pageInfo"))
    cursor = info.get("endCursor")
    return nodes, bool(info.get("hasNextPage")), (str(cursor) if cursor else None)


def head_rollup(pr: dict[str, Any]) -> Optional[dict[str, Any]]:
    commits = as_dict(pr.get("commits"))
    nodes = [n for n in (commits.get("nodes") or []) if isinstance(n, dict)]
    if not nodes:
        return None
    commit = as_dict(nodes[-1].get("commit"))
    rollup = commit.get("statusCheckRollup")
    return rollup if isinstance(rollup, dict) else None
