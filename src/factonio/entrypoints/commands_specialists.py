"""`hermes factonio specialists` (read-only): the stored specialist reviewer policy of one Repository."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from ..config.config import get_repo, list_repos, resolve_phase_model
from ..config.config.specialists import specialist_policy_view, stored_policy
from .commands_common import emit_error_and_exit, emit_json, exit_unless

SPECIALISTS_ACTIONS: tuple[str, ...] = ("list",)


def build_specialists_parser(p: Any) -> Any:
    p.add_argument("action", choices=SPECIALISTS_ACTIONS, help="list: show the stored policy (read-only).")
    p.add_argument("repo", help="Registered Repository (slug or owner/name).")
    return p


def specialist_policy_for_repo(repo: str) -> dict[str, Any]:
    """``{ok, repo, specialist_policy}`` for a registered Repository; ``ValueError`` when it is not registered or the
    registry is unreadable (never read as an empty policy)."""
    entry = get_repo(repo, list_repos())
    if entry is None:
        raise ValueError(f"Repository {repo!r} is not registered with Factonio")
    slug = str(entry.get("slug") or repo)
    code_check = resolve_phase_model("verify", repo_slug=slug, subphase="verify_code")
    view = specialist_policy_view(stored_policy(entry), code_check)
    return {"ok": bool(view["valid"]), "repo": slug, "specialist_policy": view}


def _print_policy(res: dict[str, Any]) -> None:
    view = res["specialist_policy"]
    print(f"Specialist reviewers for {res['repo']}:")
    if not view["valid"]:
        print(f"Error: stored policy is invalid: {view['error']}", file=sys.stderr)
        return
    print(f"  required revision: {view['required_policy_revision'] or 'none'}")
    if not view["reviewers"]:
        print("  (none configured)")
    for r in view["reviewers"]:
        resolved = r["resolved_model"]
        model = "/".join(str(x) for x in (resolved.get("provider"), resolved.get("model")) if x) or "unset"
        print(f"  - {r['id']} ({r['role']}): {r['name']} [model {r['model']['selection']}: {model}; "
              f"brief {r['brief_sha256'][:12]}]")


def handle_specialists(args: Any, as_json: bool, plugin_dir: Path) -> None:
    try:
        res = specialist_policy_for_repo(args.repo)
    except ValueError as exc:
        emit_error_and_exit(exc, as_json)
    if as_json:
        emit_json(res)
    else:
        _print_policy(res)
    exit_unless(res["ok"])
