"""`hermes factonio specialists`: a Repository's specialist reviewer policy (`list`, owner-only `set` / `remove`) and
a target's review (`status`)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from ..config.config import get_repo, in_worker_context, list_repos, resolve_phase_model
from ..config.config.specialists import (
    ROLES, remove_reviewer, specialist_policy_view, stored_policy, upsert_reviewer,
)
from ..foundation.vocabulary import REASONING_EFFORT_LEVELS
from ..projections.specialists import redacted_review
from ..projections.watermark import host_roots
from ..repos.registry import (
    SPECIALIST_POLICY_OWNER_ONLY_ERROR, RepoNotFoundError, SpecialistPolicyConflictError,
    SpecialistPolicyOwnerOnlyError, SpecialistPolicyUnavailableError, write_specialist_policy,
)
from ..repos.specialist_gate import specialist_status
from .commands_common import emit_error_and_exit, emit_json, exit_unless

SPECIALISTS_ACTIONS: tuple[str, ...] = ("list", "status", "set", "remove")
_WRITE_ACTIONS = ("set", "remove")
_FIELD_FLAGS = ("name", "role", "brief", "brief_file", "model", "provider", "reasoning_effort", "inherit_model")


def build_specialists_parser(p: Any) -> Any:
    p.add_argument("action", choices=SPECIALISTS_ACTIONS,
                   help="list: show the stored policy; status: show one target's required specialist review "
                        "(both read-only); set / remove: add, edit or remove one reviewer (owner-only, --confirm).")
    p.add_argument("repo", help="Registered Repository (slug or owner/name).")
    p.add_argument("reviewer", nargs="?", default=None,
                   help="set / remove: the reviewer id (^[a-z][a-z0-9-]{0,39}$; never changes after creation).")
    p.add_argument("--name", default=None, help="set: display name (one line, 1 to 80 characters).")
    p.add_argument("--role", choices=ROLES, default=None,
                   help="set: required (gates publication and landing) or advisory (shown, never waited for).")
    brief = p.add_mutually_exclusive_group()
    brief.add_argument("--brief", default=None, help="set: the reviewer's brief (1 to 8000 characters).")
    brief.add_argument("--brief-file", default=None, help="set: read the brief from this UTF-8 file.")
    model = p.add_mutually_exclusive_group()
    model.add_argument("--model", default=None, help="set: run this reviewer on a chosen model.")
    model.add_argument("--inherit-model", action="store_true",
                       help="set: run this reviewer on the Repository's Code Check model (the default when created).")
    p.add_argument("--provider", default=None, help="set: the chosen model's provider (with --model).")
    p.add_argument("--reasoning-effort", choices=REASONING_EFFORT_LEVELS, default=None,
                   help="set: the chosen model's reasoning effort (with --model).")
    p.add_argument("--expected-policy-digest", default=None,
                   help="set / remove: refuse unless the stored policy still has this policy_digest (stale edit).")
    p.add_argument("--confirm", action="store_true", help="set / remove: confirm the owner policy write.")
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


def _reviewer_fields(args: Any) -> dict[str, Any]:
    """The reviewer fields ``set`` changes (an omitted flag keeps the stored value; a new reviewer inherits the model)."""
    fields: dict[str, Any] = {k: getattr(args, k) for k in ("name", "role", "brief") if getattr(args, k) is not None}
    if args.brief_file is not None:
        try:
            fields["brief"] = Path(args.brief_file).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ValueError(f"--brief-file cannot be read as UTF-8 text: {type(exc).__name__}") from None
    if args.model is not None:
        fields["model"] = {"provider": args.provider, "model": args.model, "reasoning_effort": args.reasoning_effort}
    elif args.provider is not None or args.reasoning_effort is not None:
        raise ValueError("--provider and --reasoning-effort need --model")
    elif args.inherit_model:
        fields["model"] = None
    return fields


def _valid_current(current: Any) -> Any:
    if current is None:
        raise ValueError("the stored specialist policy is invalid: replace the whole list in the Dashboard Repository "
                         "settings (PATCH /repos/{slug})")
    return current


def _write(args: Any) -> dict[str, Any]:
    if args.change is not None or args.branch is not None or args.head_sha or args.base_branch:
        raise ValueError(f"{args.action} takes no target flags")
    if not args.reviewer:
        raise ValueError(f"{args.action} needs the reviewer id")
    if args.action == "remove":
        if any(getattr(args, k) for k in _FIELD_FLAGS):
            raise ValueError("remove takes only the reviewer id")
        fields: dict[str, Any] = {}
    else:
        fields = _reviewer_fields(args)
    if not args.confirm:
        raise ValueError(f"specialists {args.action} changes the owner policy: pass --confirm")

    def edit(current: Any) -> Any:
        if args.action == "remove":
            return remove_reviewer(_valid_current(current), args.reviewer)
        return upsert_reviewer(_valid_current(current), args.reviewer, fields)

    return write_specialist_policy(args.repo, edit, expected_policy_digest=args.expected_policy_digest, actor="cli")


def _print_write(res: dict[str, Any]) -> None:
    if not res["changed"]:
        print(f"Specialist reviewers for {res['repo']} unchanged.")
        return
    ids = ", ".join(f"{r['id']} ({r['change']})" for r in res["changed_reviewers"]) or "order only"
    print(f"Updated specialist reviewers for {res['repo']}: {ids} [decision {res['decision_id']}]")
    print(f"  required revision: {res['old_required_policy_revision'] or 'none'} -> "
          f"{res['required_policy_revision'] or 'none'}")


def handle_specialists_write(args: Any, as_json: bool) -> None:
    """``set`` / ``remove``: the worker origin is refused before any flag is read or validated."""
    if in_worker_context():
        emit_error_and_exit(SPECIALIST_POLICY_OWNER_ONLY_ERROR, as_json)
    try:
        res = _write(args)
    except SpecialistPolicyConflictError as exc:
        emit_error_and_exit(f"{exc} (expected policy_digest {exc.expected['policy_digest']})", as_json)
    except (SpecialistPolicyOwnerOnlyError, SpecialistPolicyUnavailableError, RepoNotFoundError, ValueError) as exc:
        emit_error_and_exit(exc, as_json)
    if as_json:
        emit_json(res)
    else:
        _print_write(res)


def handle_specialists(args: Any, as_json: bool, plugin_dir: Path) -> None:
    if args.action in _WRITE_ACTIONS:
        handle_specialists_write(args, as_json)
        return
    try:
        if args.reviewer is not None or args.confirm or args.expected_policy_digest is not None \
                or any(getattr(args, k) for k in _FIELD_FLAGS):
            raise ValueError(f"{args.action} is read-only and takes no reviewer id or set / remove flags")
        if args.action == "status":
            res = specialist_status(args.repo, change=args.change, branch=args.branch, head_sha=args.head_sha,
                                    base_branch=args.base_branch)
            res = {**res, "specialist_review": redacted_review(res["specialist_review"], host_roots(list_repos()))}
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
