"""merge_policy / publish_policy "ask" gate and worker completion barrier: pure decision tables, escalation
keys and approval prompts."""

from __future__ import annotations

import hashlib
import json
import secrets
from typing import Any, Callable, Optional

from ..config.config import get_repo, resolve_land_method
from ..foundation.registries import resolve_repo_forge_id
from ..foundation.validators import is_full_sha, validate_change_id, validate_default_branch
from ..verification.land_gate import needs_approval as needs_approval


# --- merge_policy / publish_policy "ask": pre_tool_call gate and post-consent one-shot authorizations ----------

POLICY_GATED_TOOLS: tuple[str, ...] = ("factonio_land_change", "factonio_publish_change")
ESCALATION_TTL_SECONDS = 600.0
POLICY_FIELD = {"factonio_land_change": "merge_policy", "factonio_publish_change": "publish_policy"}
OWNER_SURFACE = {
    "factonio_land_change": (
        "`hermes factonio land-change <repo> <change_id> --expected-head-sha <sha>` or the Dashboard "
        "(POST /land-change)"
    ),
    "factonio_publish_change": (
        "`hermes factonio publish-change <repo> <branch> --expected-head-sha <sha> --title <title>` or the Dashboard "
        "(POST /publish-change)"
    ),
}
UNATTENDED_PLATFORMS = frozenset({"webhook", "msgraph_webhook", "api_server"})
_TRUTHY = frozenset({"1", "true", "yes", "on"})

# Every effect-bearing input of one gated call, normalized identically in the hook and the handler:
# land:    (tool, slug, change_id, head_sha, method, delete_branch, allow_patch_continuity, allow_stacked_merge, fetch,
#           destination) - destination is the local forge's registered default branch, else None (the Change's base)
# publish: (tool, slug, branch, head_sha, base_branch, title, body, draft, remote)
EscalationKey = tuple[Any, ...]
MERGE_FLAGS: tuple[tuple[str, bool], ...] = (
    ("delete_branch", True), ("allow_patch_continuity", False), ("allow_stacked_merge", False), ("fetch", False),
)
APPROVING_CHOICES = frozenset({"once", "session", "always"})
MAX_PENDING_ESCALATIONS = 32


def decide_policy_gate(
    *, is_worker: bool, policy: str, approvals_off: bool, yolo: bool, interactive_human: bool,
) -> str:
    """Pure ``pre_tool_call`` decision for a policy-gated tool: ``"allow"``, ``"block"`` or ``"approve"``.

    Workers are always blocked; only a policy `verification.land_gate.needs_approval` exempts (``"auto"``) runs
    ungated; any other escalates to the human approval gate only when a human can really answer it (approvals on, no
    YOLO, an interactive session).
    """
    if is_worker:
        return "block"
    if not needs_approval(policy):
        return "allow"
    if approvals_off or yolo or not interactive_human:
        return "block"
    return "approve"


def truthy(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower() in _TRUTHY


def registered_entry(repo: Any) -> Optional[dict[str, Any]]:
    try:
        entry = get_repo(repo) if isinstance(repo, str) and repo.strip() else None
    except Exception:
        return None
    return entry if isinstance(entry, dict) and entry.get("slug") else None


def _exact_line(value: Any) -> Optional[str]:
    """A non-blank single-line string with no surrounding whitespace or control characters, else ``None``."""
    if not isinstance(value, str) or not value or value != value.strip():
        return None
    return None if any(ord(ch) < 32 or ord(ch) == 0x7F for ch in value) else value


def strict_flag(args: dict[str, Any], name: str, default: bool) -> bool:
    """A boolean argument (``default`` only when absent); any non-boolean, ``null`` included, raises."""
    if name not in args:
        return default
    value = args[name]
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")
    return value


def _land_binding(entry: dict[str, Any], args: dict[str, Any]) -> Optional[tuple[Any, ...]]:
    """The validated change id (a number, or a local branch name on the local forge) plus method and flags, and the
    destination a local branch lands onto (the registered default branch, so a later edit cannot redirect it)."""
    raw = args.get("change_id")
    if raw is None or isinstance(raw, bool):
        return None
    forge = resolve_repo_forge_id(entry)
    change_id = validate_change_id(raw, forge=forge)
    method = resolve_land_method(forge=forge, repo_slug=str(entry["slug"]), repo=entry, override=args.get("method"))
    flags = (strict_flag(args, name, default) for name, default in MERGE_FLAGS)
    destination = validate_default_branch(str(entry.get("default_branch") or "main")) if forge == "local" else None
    return (str(change_id), method, *flags, destination)


def _publish_base(entry: dict[str, Any], args: dict[str, Any]) -> Optional[str]:
    """The base branch a publish targets: the explicit ``base_branch`` or the registered default branch."""
    if args.get("base_branch") is None:
        return validate_default_branch(str(entry.get("default_branch") or "main"))
    return _exact_line(args.get("base_branch"))


def _publish_binding(entry: dict[str, Any], args: dict[str, Any]) -> Optional[tuple[Any, ...]]:
    """``body_file`` is refused under ``ask``: its content could change between approval and the push."""
    body = args.get("body")
    if args.get("body_file") is not None or not isinstance(body, (str, type(None))):
        return None
    branch, title, base = _exact_line(args.get("branch")), _exact_line(args.get("title")), _publish_base(entry, args)
    remote = _exact_line(args["remote"]) if "remote" in args else "origin"
    if not (branch and title and base and remote):
        return None
    return (branch, base, title, body or "", strict_flag(args, "draft", False), remote)


def escalation_key(tool_name: str, args: Any) -> Optional[EscalationKey]:
    """Canonical binding of every effect-bearing input of a gated call, shared by the hook and the handler;
    ``None`` (fail closed) when any input is missing or invalid: unregistered repo, non-full ``expected_head_sha``,
    bad change id, merge method or non-boolean flag (land), or a bad branch, title, base, body, remote, draft or
    any ``body_file`` (publish)."""
    if tool_name not in POLICY_GATED_TOOLS or not isinstance(args, dict):
        return None
    entry = registered_entry(args.get("repo"))
    sha = args.get("expected_head_sha")
    if entry is None or not is_full_sha(sha):
        return None
    binding = _land_binding if tool_name == "factonio_land_change" else _publish_binding
    try:
        bound = binding(entry, args)
    except (TypeError, ValueError):
        return None
    if bound is None:
        return None
    return (tool_name, str(entry["slug"]), bound[0], str(sha).lower(), *bound[1:])


def consent_kwargs(tool_name: str, cleared_key: Optional[EscalationKey]) -> dict[str, Any]:
    """The consent facts a policy-gated handler passes to ``land_change`` / ``publish_pr``, whose
    `verification.land_gate` authorization obeys them: none under ``auto`` (no ``cleared_key``), else the ``ask``
    policy and the head SHA the consumed one-shot human approval names."""
    if cleared_key is None:
        return {}
    return {POLICY_FIELD[tool_name]: "ask", "approved_head_sha": cleared_key[3]}


def escalation_rule_key(key: EscalationKey) -> str:
    """Per-invocation Hermes ``rule_key``: ``<tool>:<slug>:<target>@<sha>:<action digest>:<nonce>``.

    The SHA-256 digest binds every call parameter and the fresh nonce makes each prompt unique, so a ``session``
    or ``always`` answer can never be replayed from Hermes's approval cache for a later call.
    """
    digest = hashlib.sha256(json.dumps(list(key), separators=(",", ":")).encode("utf-8")).hexdigest()[:16]
    return f"{key[0]}:{key[1]}:{key[2]}@{key[3]}:{digest}:{secrets.token_hex(12)}"


def approve_directive(key: EscalationKey, message: str,
                      register: Callable[[str, EscalationKey], None]) -> dict[str, Any]:
    """The ``approve`` directive for ``key``: registers its non-authorizing pending escalation under a fresh
    `escalation_rule_key` that the human's answer is matched against."""
    rule_key = escalation_rule_key(key)
    register(f"plugin_rule:{rule_key}", key)
    return {"action": "approve", "message": message, "rule_key": rule_key}


def approval_message(key: EscalationKey) -> str:
    """The prompt shows exactly what the escalation key binds."""
    if key[0] == "factonio_land_change":
        _, slug, target, sha, method, *flags, destination = key
        shown = ", ".join(f"{name}={value}" for (name, _), value in zip(MERGE_FLAGS, flags, strict=True))
        shown_target = f"#{target}" if destination is None else f"branch {target}"
        onto = f" onto branch {destination}" if destination is not None else ""
        return (f"Land change {shown_target} in {slug}{onto} at head {sha} with method {method} ({shown}); "
                "merge_policy is ask.")
    _, slug, branch, sha, base, title, body, draft, remote = key
    return (f"Publish branch {branch} of {slug} at head {sha} to remote {remote} as a change to base_branch {base} "
            f"titled {title!r} (draft={draft}, body: {len(body)} chars); publish_policy is ask.")


# --- Information Barrier on worker completion summaries: the Dashboard/API scrub any string naming a restricted
# scenario to ``[redacted]`` whole, so a worker's ``kanban_complete`` summary/result must stay barrier-clean.

COMPLETION_BARRIER_TOOLS: tuple[str, ...] = ("kanban_complete",)
COMPLETION_SUMMARY_FIELDS: tuple[str, ...] = ("summary", "result")


def completion_barrier_block_message(fields: tuple[str, ...]) -> str:
    return (
        f"BLOCKED: kanban_complete {', '.join(fields)} mentions restricted verification-scenario terms, so the "
        "Dashboard/API would scrub the whole string to [redacted]. Rephrase with neutral wording such as "
        "\"hidden verification scenarios\" or \"prose verification scenarios\", with zero scenario paths or names, "
        "then retry kanban_complete."
    )
