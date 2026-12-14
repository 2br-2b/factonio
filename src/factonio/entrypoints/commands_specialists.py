"""`hermes factonio specialists` (read-only): a Repository's specialist reviewer policy and a target's review."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from ..config.config import get_repo, list_repos, resolve_phase_model
from ..config.config.specialists import specialist_policy_view, stored_policy
from ..repos.specialist_gate import specialist_status
from .commands_common import emit_error_and_exit, emit_json, exit_unless

SPECIALISTS_ACTIONS: tuple[str, ...] = ("list", "status")


def build_specialists_parser(p: Any) -> Any:
    p.add_argument("action", choices=SPECIALISTS_ACTIONS,
                   help="list: show the stored policy; status: show one target's required specialist review "
                        "(both read-only).")
    p.add_argument("repo", help="Registered Repository (slug or owner/name).")
    target = p.add_mutually_exclusive_group()
    target.add_argument("--change", type=int, default=None, help="status: the Change number.")
    target.add_argument("--branch", default=None, help="status: the local branch.")
    p.add_argument("--head-sha", default=None,
                   help="status: the head to judge (default: the branch tip or the last Merge Gate snapshot).")
    p.add_argument("--base-branch", default=None,
                   help="status: the target base (default: the default branch or the last Merge Gate snapshot).")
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


def _print_status(res: dict[str, Any]) -> None:
    review = res["specialist_review"]
    print(f"Specialist review for {res['repo']} {res['target']}: {review['state']}")
    print(f"  {review['reason']}")
    for r in review["reviewers"]:
        action = f" -> {r['action']}" if r["action"] else ""
        print(f"  - {r['id']} ({r['role']}): {r['state']}{action}")


def handle_specialists(args: Any, as_json: bool, plugin_dir: Path) -> None:
    try:
        if args.action == "status":
            res = specialist_status(args.repo, change=args.change, branch=args.branch, head_sha=args.head_sha,
                                    base_branch=args.base_branch)
        else:
            if args.change is not None or args.branch is not None or args.head_sha or args.base_branch:
                raise ValueError("list takes no target flags")
            res = specialist_policy_for_repo(args.repo)
    except ValueError as exc:
        emit_error_and_exit(exc, as_json)
    if as_json:
        emit_json(res)
    elif args.action == "status":
        _print_status(res)
    else:
        _print_policy(res)
    exit_unless(res["ok"])
