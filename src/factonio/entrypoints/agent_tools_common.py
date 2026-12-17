"""Shared agent-tool plumbing: the `ToolSpec` record, JSON envelopes, strict argument parsing and shared
schema fragments."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Callable, Optional

from ..foundation.vocabulary import REASONING_EFFORT_LEVELS


def json_ok(payload: dict[str, Any]) -> str:
    return json.dumps(payload, default=str)


def refusal_fields(exc: Any) -> dict[str, Any]:
    """``workstream`` and ``blocked_by`` of a structured refusal (``state_unknown``), else nothing."""
    blocked_by = getattr(exc, "blocked_by", None)
    return {"workstream": getattr(exc, "workstream", None), "blocked_by": blocked_by} if blocked_by else {}


def json_err(exc: Exception) -> str:
    return json.dumps({"ok": False, **refusal_fields(exc), "error": str(exc)})


def strict_int(value: Any, name: str, *, default: Optional[int] = None, minimum: int = 1) -> Optional[int]:
    """Integer tool argument: booleans, floats and non-decimal strings are rejected, never coerced."""
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer, not a boolean")
    if isinstance(value, str) and value.strip().isascii() and value.strip().isdigit():
        value = int(value.strip())
    if not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return value


@dataclass(frozen=True)
class ToolSpec:
    """One agent tool: its JSON schema parts and a handler returning the JSON payload (or raising)."""

    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[..., dict[str, Any]]

    def schema(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description, "parameters": self.parameters}


MODEL_ENTRY_SCHEMA: dict[str, Any] = {
    "anyOf": [
        {"type": "string", "description": "'provider/model' or 'model'."},
        {
            "type": "object",
            "properties": {
                "provider": {"type": "string"},
                "model": {"type": "string"},
                "label": {"type": "string"},
                "reasoning_effort": {
                    "type": "string",
                    "enum": list(REASONING_EFFORT_LEVELS),
                    "description": "Thinking effort for this member's Card (unset = worker profile default).",
                },
            },
            "required": ["model"],
        },
    ]
}


GATE_VERIFY_ON_CI_HELP = (
    "Remote CI pre-gate before the AI Code Check and Behavior Check: 'auto' requires green CI before a high-Rigor "
    "Verification Panel on PRs, 'always' before every PR Verify, 'never' runs only the local Mechanical Verification (CI "
    "stays enforced at the Merge Gate)."
)


MERGE_METHOD_HELP = (
    "Merge method factonio_land_change lands a Change with when the call omits one (global default: "
    "settings.default_merge_method, squash)."
)
MAX_RETRIES_HELP = "Max Retries per Unit before escalating (>= 1)."


def passthrough(args: dict[str, Any], *names: str) -> dict[str, Any]:
    """Optional raw arguments forwarded only when present, so the domain validates (fails closed) on them."""
    return {name: args[name] for name in names if args.get(name) is not None}


def completion_metadata(args: Any) -> Any:
    """A ``kanban_complete`` call's ``metadata``: an object as given, a JSON text decoded (undecodable: ``None``)."""
    value = args.get("metadata") if isinstance(args, Mapping) else None
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def present(args: dict[str, Any], *names: str) -> dict[str, Any]:
    """Strict boolean flags forwarded whenever the key is present, so an explicit JSON ``null`` fails closed."""
    return {name: args[name] for name in names if name in args}


UNIT_SCHEMA: dict[str, Any] = {
    "type": "string",
    "description": "Optional Unit slug (lowercase kebab-case) stamped as `- Unit:` on the Card(s) and recorded in trail.db.",
}
ALLOW_CLOSED_SCHEMA: dict[str, Any] = {
    "type": "boolean",
    "default": False,
    "description": "Spawn onto a workstream that is already closed (logged as closed_workstream_override).",
}


def strict_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean; got {value!r}")
    return value


# A Change id: the PR / MR number on github / gitlab, the branch name on the local forge.
CHANGE_ID_SCHEMA: dict[str, Any] = {
    "anyOf": [{"type": "integer", "minimum": 1}, {"type": "string"}],
    "description": "Change id: GitHub PR / GitLab MR number, or the branch name on a local-forge repository.",
}
