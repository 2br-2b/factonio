"""Shared `hermes factonio` CLI helpers: JSON / error output, exit codes and Repository policy labels."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Callable, NoReturn, Optional

from ..config.config import (
    resolve_default_gate_verify_on_ci,
    resolve_default_merge_method,
    resolve_default_publish_policy,
    resolve_gate_verify_on_ci,
    resolve_merge_method,
    resolve_publish_policy,
)
from ..foundation.store_kanban import resolve_env_workstream
from .agent_tools_common import refusal_fields


def cli_trail_context() -> dict[str, Any]:
    """Trail workstream/card/actor for CLI-originated rows, from the Kanban worker env when present."""
    card = os.environ.get("HERMES_KANBAN_TASK") or None
    return {
        "workstream": resolve_env_workstream(),
        "card_id": card,
        "actor": "worker" if card else "orchestrator",
    }


def publish_policy_label(repo: dict[str, Any]) -> str:
    """Effective publish policy for display; legacy entries inherit the global default."""
    try:
        return resolve_publish_policy(repo=repo)
    except ValueError:
        return "invalid"


def publish_policy_errors(repos: dict[str, Any]) -> list[str]:
    """Every persisted publish-policy problem (global default and per-repo, ``null``/``""`` included)."""
    errors: list[str] = []
    try:
        resolve_default_publish_policy()
    except ValueError as exc:
        errors.append(str(exc))
    for slug, r in sorted(repos.items()):
        if isinstance(r, dict) and "publish_policy" in r:
            try:
                resolve_publish_policy(repo={**r, "slug": r.get("slug") or slug})
            except ValueError as exc:
                errors.append(str(exc))
    return errors


def _effective_per_repo(
    repos: dict[str, Any], resolve_default: Callable[[], str], resolve: Callable[..., str],
) -> tuple[dict[str, Optional[str]], list[str]]:
    """``({slug: effective value or None}, errors)`` via a strict resolver pair, inherited default included."""
    effective: dict[str, Optional[str]] = {}
    errors: list[str] = []
    try:
        resolve_default()
    except ValueError as exc:
        errors.append(str(exc))
    for slug, r in sorted(repos.items()):
        try:
            effective[slug] = resolve(repo={**r, "slug": r.get("slug") or slug} if isinstance(r, dict) else None)
        except ValueError as exc:
            effective[slug] = None
            if str(exc) not in errors:
                errors.append(str(exc))
    return effective, errors


def effective_ci_pre_gates(repos: dict[str, Any]) -> tuple[dict[str, Optional[str]], list[str]]:
    """Effective ``gate_verify_on_ci`` per Repository (see `_effective_per_repo`)."""
    return _effective_per_repo(repos, resolve_default_gate_verify_on_ci, resolve_gate_verify_on_ci)


def effective_merge_methods(repos: dict[str, Any]) -> tuple[dict[str, Optional[str]], list[str]]:
    """Effective ``merge_method`` per Repository (see `_effective_per_repo`)."""
    return _effective_per_repo(repos, resolve_default_merge_method, resolve_merge_method)


def merge_method_label(repo: dict[str, Any]) -> str:
    """Effective merge method for display; ``invalid`` when a stored value fails closed."""
    try:
        return resolve_merge_method(repo=repo)
    except ValueError:
        return "invalid"


# --- Shared CLI output / error / exit helpers -------------------------------------------------------------


def emit_json(data: Any) -> None:
    """Print the machine-readable JSON contract every `--json` path shares."""
    print(json.dumps(data, indent=2, default=str))


def emit_error_and_exit(message: Any, as_json: bool, *, stream: Any = None, code: int = 1) -> NoReturn:
    """Report a fail-closed CLI error as ``{"ok": false, "error": ...}`` JSON or ``Error: ...`` text; exit ``code``."""
    if as_json:
        print(json.dumps({"ok": False, **refusal_fields(message), "error": str(message)}, indent=2))
    else:
        print(f"Error: {message}", file=stream if stream is not None else sys.stderr)
    sys.exit(code)


def exit_unless(ok: Any) -> None:
    if not ok:
        sys.exit(1)


def add_json_flag(parser: Any, help: str = "Output machine-readable JSON.") -> None:
    """Per-subcommand `--json`; ``SUPPRESS`` keeps a pre-subcommand `--json` from being clobbered."""
    parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help=help)


def bound(exact: Any) -> str:
    """``>=`` before a size that is only a lower bound (its measurement was capped or incomplete)."""
    return "" if exact else ">="


def target_badge(item: dict[str, Any]) -> str:
    """``owner/repo#N`` for a PR target, ``owner/repo@branch`` for an unpublished local branch, else ``""``."""
    pr = item.get("pr") or {}
    if pr:
        return f"{pr.get('repo')}#{pr.get('number')}"
    local = item.get("local_target") or {}
    if local:
        return f"{local.get('repo') or ''}@{local.get('branch')}"
    return ""


GATE_CI_HELP = (
    "Remote CI pre-gate before the AI Code Check and Behavior Check: 'auto' (green CI before a high-Rigor "
    "Verification Panel on PRs), 'always' (before every PR Verify) or 'never' (local Mechanical Verification only)."
)


def cli_int(text: str) -> Any:
    stripped = text.strip()
    digits = stripped[1:] if stripped.startswith("-") else stripped
    return int(stripped) if digits.isascii() and digits.isdigit() else text


def usage_error_exit(message: str, as_json: bool) -> NoReturn:
    """A CLI usage error (argparse's exit code 2) as ``{"ok": false, "error"}`` JSON or ``Error:`` on stderr."""
    if as_json:
        print(json.dumps({"ok": False, "error": message}, indent=2))
    else:
        print(f"Error: {message}", file=sys.stderr)
    sys.exit(2)
