"""Foundation-layer input validators and identifier normalizers (stdlib + `vocabulary` only).

Each validator raises ``ValueError`` with a caller-facing message; adapters (CLI, tools, HTTP) map
it to their own error surface. Every SHA check in Factonio goes through `FULL_SHA_RE`.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from collections.abc import Iterable, Mapping
from typing import Any, Callable, Optional

from .vocabulary import OPT_IN_DEFAULT, OPT_IN_STATES, REPO_OPT_IN_FIELDS, contains_holdout_reference, is_utf8_text


_HOLD_DEPTH_LIMIT = 8


def _has_holdout(value: Any, depth: int = 0) -> bool:
    """True when ``value`` (or any nested key/element within depth limit) carries a Holdout reference."""
    if depth > _HOLD_DEPTH_LIMIT:
        return True
    if isinstance(value, str):
        return contains_holdout_reference(value)
    if isinstance(value, bytes):
        return contains_holdout_reference(value.decode("utf-8", errors="replace"))
    if isinstance(value, Mapping):
        return any(_has_holdout(k, depth + 1) or _has_holdout(v, depth + 1) for k, v in value.items())
    if isinstance(value, (list, tuple, set, frozenset)):
        return any(_has_holdout(item, depth + 1) for item in value)
    return False


def _safe_repr(value: Any) -> str:
    """Fail-closed barrier-safe ``repr(value)`` so rejected inputs never echo Holdout references."""
    raw = repr(value)
    return "<redacted>" if (_has_holdout(value) or contains_holdout_reference(raw)) else raw

# A full commit id: SHA-1 (40 hex) or SHA-256 (64 hex). Callers lowercase before storing.
FULL_SHA_RE = re.compile(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")
# Lowercase-only alternation for card stamps the orchestrator writes from a validated (lowercased) SHA.
FULL_SHA_LOWER_PATTERN = r"[0-9a-f]{40}|[0-9a-f]{64}"
SLUG_RE = re.compile(r"[^a-z0-9-]+")
SAFE_WORKSTREAM_RE = SLUG_RE
WORKSTREAM_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
ARENA_ID_RE = re.compile(r"\Aar_[0-9a-f]{6,32}\Z")
UNIT_SLUG_RE = re.compile(r"\A[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?\Z")
# A toolkit tool id (`fullmatch`): a Stack Pack `toolkit` entry's `tool` and a harness.json `toolkit` list item.
TOOLKIT_TOOL_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}", re.ASCII)
# A host resource name becomes part of the env var `FACTONIO_RESOURCE_<NAME>` (uppercased), so two names may not
# differ only by case; a slot label goes into that var's comma-separated value, so it may hold neither a comma nor
# whitespace.
RESOURCE_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*", re.ASCII)
RESOURCE_LABEL_RE = re.compile(r"[^,\s]+")
# The same two rules in words, for the Desktop form to show next to its fields.
RESOURCE_NAME_HINT = "Letters, digits and _, starting with a letter. Names may not differ only by case."
RESOURCE_SLOT_HINT = "Slot names are unique and contain no spaces or commas."

_GITHUB_URL_RE = re.compile(
    r"\A(?:https?://github\.com/|git@github\.com:)([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?\Z"
)
OWNER_REPO_RE = re.compile(r"\A([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)\Z")
_OWNER_REPO_SPEC_RE = re.compile(r"\A([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?\Z")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")

RunGit = Callable[..., Any]  # (args, *, cwd) -> CompletedProcess


def normalize_repo(repo_spec: str) -> tuple[str, str]:
    """Normalize `owner/repo` (optionally ``.git``-suffixed, like a clone URL) or a GitHub URL into
    (`owner/repo`, `slug`)."""
    raw = repo_spec or ""
    m = _GITHUB_URL_RE.fullmatch(raw) or _OWNER_REPO_SPEC_RE.fullmatch(raw)
    if not m or _CONTROL_CHARS_RE.search(repo_spec):
        raise ValueError(
            f"Invalid GitHub repository {repo_spec!r}; expected 'owner/repo' or a GitHub HTTPS/SSH URL."
        )
    return _checked_repo(m.group(1), m.group(2), repo_spec)


def _checked_repo(owner: str, name: str, repo_spec: Any) -> tuple[str, str]:
    """``(owner/name, slug)``; ``.`` / ``..`` segments, a leading ``-`` or an empty slug raise ``ValueError``."""
    if any(part in (".", "..") or part.startswith("-") for part in (owner, name)):
        raise ValueError(f"Invalid repository {repo_spec!r}: '.', '..' and names starting with '-' are not repository names")
    slug = _slug_for(owner, name)
    if not slug:
        raise ValueError(f"Invalid repository {repo_spec!r}: it has no letters or digits for a slug")
    return f"{owner}/{name}", slug


DEFAULT_GITHUB_HOST = "github.com"
DEFAULT_GITLAB_HOST = "gitlab.com"
LOCAL_REPO_OWNER = "local"
_HOST_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_REPO_URL_RE = re.compile(
    r"\A(?:https?://(?P<http_host>[^/@]+)/|git@(?P<scp_host>[^/:@]+):|ssh://git@(?P<ssh_host>[^/:@]+)/)"
    r"(?P<owner>[A-Za-z0-9_.-]+)/(?P<name>[A-Za-z0-9_.-]+?)(?:\.git)?/?\Z"
)
_PORT_RE = re.compile(r"[1-9][0-9]{0,4}")
_REPO_SEGMENT_RE = re.compile(r"[A-Za-z0-9_.-]+")
_FORGE_URL_RE = re.compile(
    r"\A(?:https?://(?P<http_host>[^/@]+)/|git@(?P<scp_host>[^/:@]+):|ssh://git@(?P<ssh_host>[^/@]+)/)"
    r"(?P<path>.+?)(?:\.git)?/?\Z"
)
_CHANGE_NUMBER_RE = re.compile(r"[1-9][0-9]{0,9}")
_MAX_CHANGE_NUMBER = 9_999_999_999  # the largest `_CHANGE_NUMBER_RE` value, so int and str ids share one range
_NUMBERED_CHANGE_FORGES: tuple[str, ...] = ("github", "gitlab")
# What `git check-ref-format --branch` forbids in a branch name (revision operators such as `main~1` / `@{-1}`,
# globs, controls, `..`, dot-led components, `.lock` components, a trailing dot) plus a backslash and stray slashes.
_BAD_LOCAL_BRANCH_RE = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]|\.\.|@\{|(?:^|/)\.|\.lock(?:/|$)|\.$|^/|/$|//")
_LOCAL_NAME_JUNK_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_URL_SCHEME_RE = re.compile(r"\A([A-Za-z][A-Za-z0-9+.-]*)://")


def validate_github_host(value: Any, field: str = "host") -> str:
    """A strict lowercase RFC-1123 FQDN (at least two labels, <= 253 chars); anything else raises ``ValueError``.

    Schemes, paths, ports, user info, whitespace, control characters, uppercase, ``..``, leading/trailing
    ``.`` or ``-`` and Information Barrier references are refused, never normalized away.
    """
    if not _is_hostname(value):
        raise ValueError(f"{field} must be a lowercase hostname such as 'github.example.com'; got {value!r}")
    return value


def _is_hostname(value: Any) -> bool:
    labels = value.split(".") if isinstance(value, str) else []
    return (
        len(labels) >= 2
        and len(value) <= 253
        and all(_HOST_LABEL_RE.fullmatch(label) for label in labels)
        and not contains_holdout_reference(value)
    )


def validate_forge_host(value: Any, field: str = "host") -> str:
    """`validate_github_host` plus an optional ``:port`` (``1..65535``, no sign or leading zero), e.g.
    ``gitlab.internal:8443``; anything else raises ``ValueError`` (never normalized)."""
    name, sep, port = value.partition(":") if isinstance(value, str) else ("", "", "")
    port_ok = not sep or (_PORT_RE.fullmatch(port) is not None and int(port) <= 65535)
    if not (_is_hostname(name) and port_ok):
        raise ValueError(
            f"{field} must be a lowercase hostname with an optional :port such as 'gitlab.example.com:8443'; "
            f"got {value!r}"
        )
    return value


def validate_repo_path(value: Any, *, max_segments: Optional[int] = None, field: str = "repo") -> str:
    """A forge repository path ``group/subgroup/.../repo``: at least 2 ``[A-Za-z0-9_.-]`` segments (at most
    ``max_segments``), none ``.``, ``..``, empty or ``-``-leading, and no Information Barrier reference."""
    segments = value.split("/") if isinstance(value, str) else []
    too_many = max_segments is not None and len(segments) > max_segments
    if len(segments) < 2 or too_many or not all(_REPO_SEGMENT_RE.fullmatch(s) for s in segments):
        raise ValueError(f"{field} must be a 'group/.../repo' path of [A-Za-z0-9_.-] segments; got {value!r}")
    if any(s in (".", "..") or s.startswith("-") for s in segments):
        raise ValueError(f"Invalid repository {value!r}: '.', '..' and names starting with '-' are not repository names")
    if contains_holdout_reference(value):
        raise ValueError(f"{field} must not contain Information Barrier references")
    return value


def parse_forge_repo_spec(
    spec: Any, *, default_host: Optional[str], host: Optional[str] = None, max_segments: Optional[int] = None,
) -> tuple[str, str, Optional[str]]:
    """``(path, slug, host)`` for a bare ``group/.../repo`` path or an HTTPS / SCP-SSH / ``ssh://`` URL whose host
    may carry a ``:port``. The host is ``None`` when it equals ``default_host``; an explicit ``host`` must agree
    with a URL's host (fail closed), and a URL host is compared lowercased."""
    explicit = None if host is None else validate_forge_host(host)
    raw = spec if isinstance(spec, str) and not _CONTROL_CHARS_RE.search(spec) else ""
    url = _FORGE_URL_RE.fullmatch(raw)
    if url is None:
        path, resolved = (raw[:-4] if raw.endswith(".git") else raw), explicit
    else:
        url_host = str(url.group("http_host") or url.group("scp_host") or url.group("ssh_host"))
        url_host = validate_forge_host(url_host.lower() if url_host.isascii() else url_host)
        if explicit is not None and explicit != url_host:
            raise ValueError(f"host {explicit!r} conflicts with the repository URL host {url_host!r}")
        path, resolved = url.group("path"), url_host
    path = validate_repo_path(path, max_segments=max_segments)
    slug = SLUG_RE.sub("-", "-".join(path.split("/")).lower()).strip("-")[:64]
    if not slug:
        raise ValueError(f"Invalid repository {spec!r}: it has no letters or digits for a slug")
    return path, slug, None if resolved == default_host else resolved


def _slug_for(owner: str, name: str) -> str:
    return SLUG_RE.sub("-", f"{owner}-{name}".lower()).strip("-")[:64]


def parse_repo_spec(repo_spec: str, *, host: Optional[str] = None) -> tuple[str, str, Optional[str]]:
    """``(owner/repo, slug, host)`` for ``owner/repo`` or an HTTPS / SCP-SSH / ``ssh://`` URL on any valid host.

    The returned host is ``None`` for ``github.com`` so default-host callers stay byte-for-byte unchanged. An
    explicit host must agree with a URL's host (fail closed on a mismatch); a URL host is compared lowercased.
    """
    explicit = None if host is None else validate_github_host(host)
    raw = repo_spec if isinstance(repo_spec, str) and not _CONTROL_CHARS_RE.search(repo_spec) else ""
    url = _REPO_URL_RE.fullmatch(raw)
    if url is None:
        full, slug = normalize_repo(raw)
        resolved = explicit
    else:
        url_host = str(url.group("http_host") or url.group("scp_host") or url.group("ssh_host"))
        url_host = validate_github_host(url_host.lower() if url_host.isascii() else url_host)
        if explicit is not None and explicit != url_host:
            raise ValueError(f"host {explicit!r} conflicts with the repository URL host {url_host!r}")
        (full, slug), resolved = _checked_repo(url["owner"], url["name"], repo_spec), url_host
    return full, slug, None if resolved == DEFAULT_GITHUB_HOST else resolved


def has_local_owner(full_repo: Any) -> bool:
    """Whether ``full_repo`` is ``<owner>/...`` with the reserved ``local`` owner (case-insensitive), valid or not."""
    owner, slash, _ = full_repo.strip().partition("/") if isinstance(full_repo, str) else ("", "", "")
    return bool(slash) and owner.lower() == LOCAL_REPO_OWNER


def is_local_repo_name(full_repo: Any) -> bool:
    """True for a valid ``local/<name>`` registry identity: owner compared case-insensitively, and a name that is
    neither ``.`` nor ``..`` and has at least one letter or digit (so its slug never collapses to ``local``)."""
    match = OWNER_REPO_RE.fullmatch(full_repo) if isinstance(full_repo, str) else None
    return (
        match is not None
        and match.group(1).lower() == LOCAL_REPO_OWNER
        and any(ch.isalnum() for ch in match.group(2))
    )


def is_local_only_entry(entry: Any) -> bool:
    """A registry entry flagged ``local_only`` or owned by ``local/`` (never reachable through ``gh``).

    Any ``local/`` owner counts, even an invalid name such as ``local/..``: the remote path fails closed.
    """
    return isinstance(entry, Mapping) and (entry.get("local_only") is True or has_local_owner(entry.get("repo")))


def is_network_remote_url(url: Any) -> bool:
    """Whether git reaches ``url`` over the network: any ``<scheme>://`` except ``file://``, or SCP-like
    ``[user@]host:path`` (a ``:`` before any ``/``, git's own rule). Filesystem paths are not network remotes."""
    raw = url.strip() if isinstance(url, str) else ""
    scheme = _URL_SCHEME_RE.match(raw)
    if scheme is not None:
        return scheme.group(1).lower() != "file"
    head, colon, _ = raw.partition(":")
    return bool(colon and head) and "/" not in head


def derive_local_repo_name(path_name: Any) -> tuple[str, str]:
    """``("local/<name>", "local-<name>")`` from a checkout directory leaf; ``ValueError`` when nothing safe remains."""
    name = _LOCAL_NAME_JUNK_RE.sub("-", path_name if isinstance(path_name, str) else "").strip("-.")
    if not any(ch.isalnum() for ch in name) or contains_holdout_reference(name):
        raise ValueError(f"cannot derive a local repository name from {path_name!r}; pass repo='local/<name>'")
    return f"{LOCAL_REPO_OWNER}/{name}", _slug_for(LOCAL_REPO_OWNER, name)


def make_workstream(repo_slug: str, *, issue_number: Optional[int] = None, label: Optional[str] = None) -> str:
    """Generate a clean kebab-case Workstream slug."""
    base = SLUG_RE.sub("-", repo_slug.lower()).strip("-")
    if issue_number is not None:
        return f"{base}-i{int(issue_number)}"[:64]
    if label:
        tail = SLUG_RE.sub("-", label.lower()).strip("-")[:24]
        if tail:
            return f"{base}-{tail}"[:64]
    return f"{base}-{int(time.time()) % 100000}"[:64]


def safe_workstream_dirname(workstream: Optional[str]) -> str:
    """One safe path component for a workstream's run directory (``default`` when empty)."""
    return SAFE_WORKSTREAM_RE.sub("-", (workstream or "default").lower()).strip("-") or "default"


def single_line(text: Any) -> str:
    """Collapse newlines/control characters to single spaces so a value fits one Markdown line."""
    return " ".join(_CONTROL_CHARS_RE.sub(" ", str(text or "")).split())


def stamp_token(value: Any, default: str) -> str:
    """Single-line, backtick-free rendering of a stamp field so it cannot break the panel stamp parser."""
    return single_line(str(value or "").replace("`", "'")) or default


def require_clean_str(value: Any, field: str, *, optional: bool = False, non_empty: bool = False) -> None:
    """The one preflight check for every caller string that can reach git, gh, a UTF-8 file or trail.db."""
    if value is None and optional:
        return
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string; got {type(value).__name__}")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise ValueError(f"{field} is not valid UTF-8 (contains unencodable characters)") from None
    if "\x00" in value:
        raise ValueError(f"{field} must not contain NUL (\\x00) characters")
    if non_empty and not value.strip():
        raise ValueError(f"{field} must be a non-empty string")


def is_full_sha(value: Any) -> bool:
    """True for a full 40/64-hex commit id (any case, no surrounding whitespace)."""
    return isinstance(value, str) and FULL_SHA_RE.fullmatch(value) is not None


def validate_full_sha(value: Any, field: str = "expected_head_sha") -> str:
    """Accept only a full 40/64-hex commit id (lowercased); abbreviations, refs and any surrounding whitespace or
    control character are refused (strip raw ``git`` stdout at the subprocess boundary, never here)."""
    sha = value.lower() if isinstance(value, str) else ""
    if not FULL_SHA_RE.fullmatch(sha):
        raise ValueError(f"{field} must be a full 40- or 64-character hex commit SHA; got {_safe_repr(value)}")
    return sha


def validate_pr_number(value: Any, field: str = "pr_number") -> int:
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a positive integer; got {_safe_repr(value)}")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field} must be a positive integer; got {_safe_repr(value)}") from None
    if number < 1 or (isinstance(value, float) and value != number):
        raise ValueError(f"{field} must be a positive integer; got {_safe_repr(value)}")
    return number


def validate_change_id(value: Any, *, forge: str = "github", field: str = "change_id") -> int | str:
    """A Change id: a positive ``int`` (or its canonical decimal string) on ``github`` / ``gitlab``; a plain branch
    name (`validate_branch_field`, never ``HEAD`` / ``@``, anything `git check-ref-format --branch` rejects such as
    ``main~1`` or ``@{-1}``, a backslash, a leading / trailing / doubled ``/`` or a holdout reference) on ``local``;
    numbered ids share one range for both representations."""
    if forge == "local":
        branch = validate_branch_field(value, field)
        if branch in ("HEAD", "@") or _BAD_LOCAL_BRANCH_RE.search(branch) or contains_holdout_reference(branch):
            raise ValueError(f"{field} {branch!r} is not a valid local branch name")
        return branch
    if forge not in _NUMBERED_CHANGE_FORGES:
        raise ValueError(f"unknown forge {forge!r}")
    if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= _MAX_CHANGE_NUMBER:
        return value
    if isinstance(value, str) and _CHANGE_NUMBER_RE.fullmatch(value):
        return int(value)
    raise ValueError(f"{field} must be a positive integer on the {forge} forge; got {value!r}")


def validate_retry_limit(value: Any, field: str = "max_retries") -> int:
    """A Retry limit: a real ``int`` (never ``bool``) ``>= 1``; anything else raises ``ValueError``."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{field} must be an integer >= 1; got {_safe_repr(value)}")
    return value


def validate_opt_in(value: Any, *, source: str) -> str:
    """A per-Repository opt-in state (space-trimmed, any case, no control chars) in `OPT_IN_STATES`, else ``ValueError``."""
    norm = value.strip().lower() if isinstance(value, str) and not _CONTROL_CHARS_RE.search(value) else ""
    if norm not in OPT_IN_STATES:
        raise ValueError(f"{source} must be one of {', '.join(OPT_IN_STATES)}; got {_safe_repr(value)}")
    return norm


def effective_opt_ins(entry: Optional[Mapping[str, Any]]) -> dict[str, str]:
    """Each `REPO_OPT_IN_FIELDS` setting of a registry entry: its stored state, `OPT_IN_DEFAULT` when absent/invalid."""
    found = entry if isinstance(entry, Mapping) else {}
    result: dict[str, str] = {}
    for field in REPO_OPT_IN_FIELDS:
        try:
            result[field] = validate_opt_in(found[field], source=field) if field in found else OPT_IN_DEFAULT
        except ValueError:
            result[field] = OPT_IN_DEFAULT
    return result


# `models --phase` selector (canonical and legacy spelling) -> (model-slot phase key, verification subphase).
MODEL_PHASE_SELECTORS: dict[str, tuple[str, Optional[str]]] = {
    "define": ("define", None),
    "design": ("design", None),
    "build": ("build", None),
    "implement": ("build", None),
    "verify": ("verify", None),
    "verify-code": ("verify", "verify-code"),
    "verify-diff": ("verify", "verify-code"),
    "verify-behavior": ("verify", "verify-behavior"),
    "verify-blackbox": ("verify", "verify-behavior"),
    "watchdog": ("watchdog", None),
    "summary": ("summary", None),
}


def resolve_model_phase_selector(phase: Any) -> tuple[str, Optional[str]]:
    """``(phase, subphase)`` for a `MODEL_PHASE_SELECTORS` name (trimmed, any case); ``ValueError`` otherwise."""
    selector = MODEL_PHASE_SELECTORS.get(phase.strip().lower()) if isinstance(phase, str) else None
    if selector is None:
        raise ValueError(f"Unknown phase {phase!r} (expected one of {', '.join(MODEL_PHASE_SELECTORS)})")
    return selector


def validate_default_branch(value: Any) -> str:
    """A plain branch name, never stripped: never a refspec (``:``, leading ``+``), an option (leading ``-``), a range
    (``..``), any ASCII / Unicode whitespace (even leading or trailing), or a control / C1 / line-separator character."""
    if not isinstance(value, str) or not value:
        raise ValueError(f"default_branch must be a non-empty branch name; got {_safe_repr(value)}")
    if _CONTROL_CHARS_RE.search(value):
        raise ValueError(f"default_branch must not contain control characters; got {_safe_repr(value)}")
    if value[0] in "-+":
        raise ValueError(f"default_branch must not start with '-' or '+'; got {_safe_repr(value)}")
    if ".." in value or ":" in value:
        raise ValueError(f"default_branch must not contain '..' or ':'; got {_safe_repr(value)}")
    if any(ch.isspace() for ch in value):
        raise ValueError(f"default_branch must not contain whitespace; got {_safe_repr(value)}")
    return value


def validate_branch_field(value: Any, field: str) -> str:
    try:
        return validate_default_branch(value)
    except ValueError as exc:
        raise ValueError(str(exc).replace("default_branch", field, 1)) from None


def validate_git_ref_name(cwd: Path, name: str, field: str, *, run_git: RunGit) -> None:
    """Refuse anything git would not accept as a plain branch name (``@``, ``main~1``, ``@{-1}``, ``HEAD``...).

    ``run_git(args, cwd=...)`` is injected (usually `git_cli.run_git`) so this module stays git-free.
    """
    if name == "@":
        raise ValueError(f"{field} {name!r} is not a valid branch name")
    for args in (["check-ref-format", f"refs/heads/{name}"], ["check-ref-format", "--branch", name]):
        if run_git(args, cwd=cwd).returncode != 0:
            raise ValueError(f"{field} {name!r} is not a valid branch name")
    if name == "HEAD":
        raise ValueError(f"{field} {name!r} is not a valid branch name")


def validate_workstream_slug(value: Any, field: str = "workstream") -> str:
    """A workstream usable as one path component: no separators, ``..``, controls or holdout."""
    if (
        not isinstance(value, str)
        or not WORKSTREAM_RE.fullmatch(value)
        or ".." in value
        or contains_holdout_reference(value)
    ):
        raise ValueError(f"{field} must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,127}}$ (no '..').")
    return value


def validate_unit_slug(value: Any, field: str = "unit") -> str:
    """A `Unit` slug: lowercase kebab-case `UNIT_SLUG_RE` after ``lower()`` (never stripped); idempotent.

    Non-strings, non-UTF-8, NUL / control / ANSI / line-separator characters and any holdout reference
    are refused (``ValueError``) before normalization, so nothing is silently coerced into a valid slug.
    """
    require_clean_str(value, field)
    if _CONTROL_CHARS_RE.search(value) or contains_holdout_reference(value):
        raise ValueError(f"{field} must not contain control characters or Information Barrier references")
    slug = value.lower()
    if not UNIT_SLUG_RE.fullmatch(slug) or contains_holdout_reference(slug):
        raise ValueError(f"{field} must be a lowercase kebab-case slug matching {UNIT_SLUG_RE.pattern}; got {value!r}")
    return slug


IDEMPOTENCY_KEY_MAX_LEN = 128


def validate_idempotency_key(value: Any, field: str = "idempotency_key") -> str:
    """A client idempotency key, returned unchanged: a non-empty UTF-8 string of at most `IDEMPOTENCY_KEY_MAX_LEN`
    characters with no whitespace, control characters or Information Barrier references (never trimmed)."""
    require_clean_str(value, field)
    if not 1 <= len(value) <= IDEMPOTENCY_KEY_MAX_LEN:
        raise ValueError(f"{field} must be 1-{IDEMPOTENCY_KEY_MAX_LEN} characters long")
    if _CONTROL_CHARS_RE.search(value) or any(ch.isspace() for ch in value):
        raise ValueError(f"{field} must not contain whitespace or control characters")
    if contains_holdout_reference(value):
        raise ValueError(f"{field} must not contain Information Barrier references")
    return value


def _fingerprint_text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def decision_request_fingerprint(
    *,
    decision: str,
    actor: Optional[str] = None,
    phase: Optional[str] = None,
    why: Optional[str] = None,
    workstream: Optional[str] = None,
    repo_slug: Optional[str] = None,
    card_id: Optional[str] = None,
    result: Optional[str] = None,
    supersedes_id: Optional[str] = None,
    evidence: Optional[Mapping[str, Any]] = None,
) -> str:
    """SHA-256 hex digest of one decision request's canonical JSON (sorted keys, no NaN).

    Text fields are compared stripped (``None`` equals ``""``) and evidence is compared by value, so a replay
    with reordered evidence keys has the same fingerprint; non-JSON evidence raises ``TypeError`` / ``ValueError``.
    """
    texts = {"actor": actor, "decision": decision, "phase": phase, "why": why, "workstream": workstream,
             "repo_slug": repo_slug, "card_id": card_id, "result": result, "supersedes_id": supersedes_id}
    payload: dict[str, Any] = {name: _fingerprint_text(value) for name, value in texts.items()}
    payload["evidence"] = dict(evidence or {})
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# `cache_env`: environment variables a Harness may point into an isolated throwaway cache directory. Names that
# change how a program is found, loaded or executed, or that carry credentials, are refused.
CACHE_ENV_KEY_RE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
BLOCKED_CACHE_ENV_KEYS: frozenset[str] = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "PWD", "OLDPWD", "IFS", "ENV", "BASH_ENV", "TMPDIR", "TMP", "TEMP",
    "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONUSERBASE", "NODE_OPTIONS", "NODE_PATH", "JAVA_TOOL_OPTIONS",
    "RUSTFLAGS", "GOFLAGS", "CC", "CXX", "CFLAGS", "CXXFLAGS", "LDFLAGS", "RUBYOPT", "RUBYLIB", "PERL5LIB",
    "PERL5OPT", "CLASSPATH", "RUSTC", "RUSTDOC", "CARGO_BUILD_RUSTC", "CARGO_BUILD_RUSTDOC",
})
BLOCKED_CACHE_ENV_PREFIXES: tuple[str, ...] = (
    "LD_", "DYLD_", "FACTONIO_", "HERMES_", "GIT_", "SSH_", "AWS_", "GITHUB_", "GITLAB_", "OPENAI_", "ANTHROPIC_",
    "GOOGLE_", "VERTEX_",
)
# Compiler wrappers, linkers and runners switch the toolchain: they belong in `.cargo/config.toml` or argv.
BLOCKED_CACHE_ENV_SUFFIXES: tuple[str, ...] = (
    "_OPTIONS", "_OPTS", "_FLAGS", "_TOKEN", "_SECRET", "_KEY", "_PASSWORD", "_WRAPPER", "_LINKER", "_RUNNER",
)
_SECRET_MARKERS: tuple[str, ...] = ("TOKEN", "SECRET", "PASSWORD", "CREDENTIAL")
CACHE_DIR_PLACEHOLDER = "{cache_dir}"
MAX_CACHE_ENV_ENTRIES = 64
_REL_SEGMENT_RE = re.compile(r"[A-Za-z0-9_.-]{1,128}")
MAX_REL_PATH_LEN = 256
MAX_REGENERABLE_DIRS = 64
# Never regenerable: pruning these would hide the repository itself or its Harness from every check.
PROTECTED_REPO_DIRS: frozenset[str] = frozenset({".git", ".factonio"})


def validate_cache_env_key(value: Any, field: str = "cache_env") -> str:
    """An uppercase `CACHE_ENV_KEY_RE` environment variable name outside every blocked name, prefix and suffix
    (loader / interpreter / toolchain switches, Factonio / Hermes / Git / cloud namespaces and credentials)."""
    if not isinstance(value, str) or CACHE_ENV_KEY_RE.fullmatch(value) is None:
        raise ValueError(f"{field} key must match {CACHE_ENV_KEY_RE.pattern}; got {_safe_repr(value)}")
    if contains_holdout_reference(value):
        raise ValueError(f"{field} key must not contain Information Barrier references")
    blocked = (
        value in BLOCKED_CACHE_ENV_KEYS
        or value.startswith(BLOCKED_CACHE_ENV_PREFIXES)
        or value.endswith(BLOCKED_CACHE_ENV_SUFFIXES)
        or any(marker in value for marker in _SECRET_MARKERS)
    )
    if blocked:
        raise ValueError(f"{field} key {_safe_repr(value)} is a blocked environment variable")
    return value


def _rel_segments(value: Any) -> Optional[list[str]]:
    """The ``/`` segments of a normalized relative path, or None: no empty / ``.`` / ``..`` segment, leading or
    trailing ``/``, backslash, glob, brace, whitespace, shell metacharacter or Information Barrier reference, at most
    `MAX_REL_PATH_LEN` long."""
    if not isinstance(value, str) or len(value) > MAX_REL_PATH_LEN or contains_holdout_reference(value):
        return None
    segments = value.split("/")
    if not all(_REL_SEGMENT_RE.fullmatch(s) and s not in (".", "..") for s in segments):
        return None
    return segments


def validate_cache_env_template(value: Any, field: str = "cache_env") -> str:
    """Exactly ``{cache_dir}`` or ``{cache_dir}/<normalized relative path>`` (see `_rel_segments`)."""
    if value == CACHE_DIR_PLACEHOLDER:
        return value
    prefix = CACHE_DIR_PLACEHOLDER + "/"
    if not isinstance(value, str) or not value.startswith(prefix) or _rel_segments(value[len(prefix):]) is None:
        raise ValueError(f"{field} value must be {CACHE_DIR_PLACEHOLDER!r} or '{prefix}<relative path>' without "
                         f"'.', '..', backslashes, braces or shell metacharacters; got {_safe_repr(value)}")
    return value


def _cache_env_mapping(value: Any, field: str) -> Mapping[Any, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{field} must be a mapping of environment variable names to templates")
    if len(value) > MAX_CACHE_ENV_ENTRIES:
        raise ValueError(f"{field} must declare at most {MAX_CACHE_ENV_ENTRIES} variables")
    return value


def validate_cache_env(value: Any, field: str = "cache_env") -> dict[str, str]:
    """A ``{NAME: template}`` mapping of at most `MAX_CACHE_ENV_ENTRIES` validated entries (a copy, in order)."""
    return {validate_cache_env_key(k, field): validate_cache_env_template(v, f"{field}.{k}")
            for k, v in _cache_env_mapping(value, field).items()}


def validate_manifest_cache_env(value: Any, field: str = "cache_env") -> dict[str, Optional[str]]:
    """A schema-v3 manifest ``cache_env``: `validate_cache_env`, except a ``None`` value opts a key out of every
    Stack Pack default (only ``None`` itself; any other non-string still fails closed)."""
    return {validate_cache_env_key(k, field): None if v is None else validate_cache_env_template(v, f"{field}.{k}")
            for k, v in _cache_env_mapping(value, field).items()}


def validate_regenerable_dir(value: Any, field: str = "regenerable_dirs") -> str:
    """A normalized repository-relative directory (see `_rel_segments`) with no `PROTECTED_REPO_DIRS` segment."""
    segments = _rel_segments(value)
    if segments is None:
        raise ValueError(f"{field} entry must be a normalized repository-relative directory without '.', '..', "
                         f"globs, backslashes or a leading/trailing '/'; got {_safe_repr(value)}")
    if PROTECTED_REPO_DIRS.intersection(segments):
        raise ValueError(f"{field} entry {_safe_repr(value)} must not name .git or .factonio")
    return value


def validate_regenerable_dirs(value: Any, field: str = "regenerable_dirs") -> list[str]:
    """A list of at most `MAX_REGENERABLE_DIRS` unique `validate_regenerable_dir` entries (a copy, in order)."""
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a list of repository-relative directories")
    if len(value) > MAX_REGENERABLE_DIRS:
        raise ValueError(f"{field} must declare at most {MAX_REGENERABLE_DIRS} directories")
    dirs = [validate_regenerable_dir(item, field) for item in value]
    if len(set(dirs)) != len(dirs):
        raise ValueError(f"{field} must not repeat a directory")
    return dirs


# `mise exec` tool specs: `name@version`, never starting with `-` (no option injection) or carrying a shell character.
MISE_TOOL_SPEC_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./:-]{0,63}@[A-Za-z0-9][A-Za-z0-9_.+-]{0,63}")


def validate_runner_rel_path(value: Any, field: str = "path", *, allowed_suffixes: tuple[str, ...] = ()) -> str:
    """A normalized repository-relative file path (see `_rel_segments`) outside `PROTECTED_REPO_DIRS`, ending with
    one of ``allowed_suffixes`` when any are given."""
    segments = _rel_segments(value)
    if segments is None:
        raise ValueError(f"{field} must be a normalized repository-relative path without '.', '..', globs, "
                         f"backslashes or a leading/trailing '/'; got {_safe_repr(value)}")
    if PROTECTED_REPO_DIRS.intersection(segments):
        raise ValueError(f"{field} {_safe_repr(value)} must not name .git or .factonio")
    if allowed_suffixes and not value.endswith(allowed_suffixes):
        raise ValueError(f"{field} must end with {' or '.join(allowed_suffixes)}; got {_safe_repr(value)}")
    return value


def validate_mise_tool_spec(value: Any, field: str = "tools") -> str:
    """A `MISE_TOOL_SPEC_RE` ``name@version`` tool spec free of Information Barrier references."""
    if not isinstance(value, str) or MISE_TOOL_SPEC_RE.fullmatch(value) is None or contains_holdout_reference(value):
        raise ValueError(f"{field} entry must be a 'name@version' tool spec matching {MISE_TOOL_SPEC_RE.pattern}; "
                         f"got {_safe_repr(value)}")
    return value


def validate_container_abs_path(value: Any, field: str = "workspace_folder") -> str:
    """A normalized absolute POSIX container path: ``/`` plus a `_rel_segments` path (never ``/`` itself)."""
    if not isinstance(value, str) or not value.startswith("/") or _rel_segments(value[1:]) is None:
        raise ValueError(f"{field} must be a normalized absolute container path such as /workspaces/repo, without "
                         f"'.', '..', a trailing '/' or shell metacharacters; got {_safe_repr(value)}")
    return value


# `dep_cache`: lockfile-keyed copy-on-write snapshots of relocatable dependency trees. Trees that embed absolute
# paths or interpreter locations (virtualenvs, Elixir / Ruby build trees) are never cached.
NON_RELOCATABLE_DEP_DIRS: tuple[str, ...] = (
    ".venv", "venv", "__pypackages__", ".tox", ".nox", "_build", "deps", ".bundle", "vendor/bundle",
)
DEP_TREE_KEYS: frozenset[str] = frozenset({"installer", "dir", "lockfiles", "probes"})
DEP_CACHE_KEYS: frozenset[str] = frozenset({"trees", "max_entries", "max_bytes"})
MAX_DEP_ARGV_TOKENS = 8
MAX_DEP_PROBES = 3
MAX_DEP_LOCKFILES = 8
MAX_DEP_TREES = 8
MAX_DEP_ENTRIES = 64
DEFAULT_DEP_ENTRIES = 6
GIB = 1024 ** 3
MIN_DEP_BYTES = GIB
MAX_DEP_BYTES = 1024 * GIB
DEFAULT_DEP_BYTES = 20 * GIB


def validate_dep_argv(value: Any, field: str) -> list[str]:
    """1..`MAX_DEP_ARGV_TOKENS` argv tokens, each a non-blank UTF-8 string without NUL or other control characters
    or an Information Barrier reference (kept verbatim)."""
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_DEP_ARGV_TOKENS:
        raise ValueError(f"{field} must be an argv list of 1 to {MAX_DEP_ARGV_TOKENS} strings; got {_safe_repr(value)}")
    for idx, token in enumerate(value):
        if not isinstance(token, str) or not token.strip() or _CONTROL_CHARS_RE.search(token) \
                or not is_utf8_text(token) or contains_holdout_reference(token):
            raise ValueError(f"{field}[{idx}] must be a non-blank UTF-8 string without control characters or "
                             f"Information Barrier references; got {_safe_repr(token)}")
    return list(value)


def _non_relocatable(segments: list[str]) -> bool:
    path = "/" + "/".join(segments) + "/"
    return any(f"/{name}/" in path for name in NON_RELOCATABLE_DEP_DIRS)


def validate_dep_dir(value: Any, field: str = "dir") -> str:
    """A normalized relative directory (`_rel_segments`) outside `PROTECTED_REPO_DIRS` and every
    `NON_RELOCATABLE_DEP_DIRS` tree, both compared case-folded (a case-insensitive volume reads ``.GIT`` as
    ``.git``)."""
    segments = _rel_segments(value)
    if segments is not None:
        segments = [s.lower() for s in segments]
    if segments is None or PROTECTED_REPO_DIRS.intersection(segments):
        raise ValueError(f"{field} must be a normalized relative directory outside .git and .factonio, without "
                         f"'.', '..', globs, backslashes or a leading/trailing '/'; got {_safe_repr(value)}")
    if _non_relocatable(segments):
        raise ValueError(f"{field} {_safe_repr(value)} names a non-relocatable dependency tree "
                         f"({', '.join(NON_RELOCATABLE_DEP_DIRS)})")
    return str(value)


def _dep_list(value: Any, field: str, low: int, high: int) -> list[Any]:
    if not isinstance(value, list) or not low <= len(value) <= high:
        raise ValueError(f"{field} must be a list of {low} to {high} entries; got {_safe_repr(value)}")
    return value


def validate_dep_tree(value: Any, field: str = "dep_cache.trees[]") -> dict[str, Any]:
    """One ``{installer, dir, lockfiles, probes?}`` tree: an `validate_dep_argv` installer prefix, a
    `validate_dep_dir` directory, 1..`MAX_DEP_LOCKFILES` distinct relative lockfile paths and at most
    `MAX_DEP_PROBES` probe argvs (a fresh copy, ``probes`` always present)."""
    if not isinstance(value, Mapping) or not {"installer", "dir", "lockfiles"} <= set(value) <= DEP_TREE_KEYS:
        raise ValueError(f"{field} must be an object with installer, dir, lockfiles and optional probes")
    lockfiles = [validate_runner_rel_path(p, f"{field}.lockfiles[]")
                 for p in _dep_list(value["lockfiles"], f"{field}.lockfiles", 1, MAX_DEP_LOCKFILES)]
    if len(set(lockfiles)) != len(lockfiles):
        raise ValueError(f"{field}.lockfiles must not repeat a path")
    probes = _dep_list(value.get("probes", []), f"{field}.probes", 0, MAX_DEP_PROBES)
    return {"installer": validate_dep_argv(value["installer"], f"{field}.installer"),
            "dir": validate_dep_dir(value["dir"], f"{field}.dir"), "lockfiles": lockfiles,
            "probes": [validate_dep_argv(p, f"{field}.probes[{i}]") for i, p in enumerate(probes)]}


def _dep_bound(value: Any, field: str, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{field} must be an integer from {low} to {high}; got {_safe_repr(value)}")
    return value


def validate_dep_cache(value: Any) -> Optional[dict[str, Any]]:
    """A schema-v3 ``dep_cache``: ``None`` (absent / ``null``: disabled), else ``{max_entries, max_bytes}`` (defaults
    `DEFAULT_DEP_ENTRIES` / `DEFAULT_DEP_BYTES`) plus ``trees`` only when declared (omitted: the matched Stack
    Packs' default trees; ``[]``: nothing cached) of at most `MAX_DEP_TREES` non-overlapping `validate_dep_tree`
    entries."""
    if value is None:
        return None
    if not isinstance(value, Mapping) or not set(value) <= DEP_CACHE_KEYS:
        raise ValueError(f"dep_cache must be null or an object with optional {', '.join(sorted(DEP_CACHE_KEYS))}")
    out: dict[str, Any] = {
        "max_entries": _dep_bound(value.get("max_entries", DEFAULT_DEP_ENTRIES), "dep_cache.max_entries", 1,
                                  MAX_DEP_ENTRIES),
        "max_bytes": _dep_bound(value.get("max_bytes", DEFAULT_DEP_BYTES), "dep_cache.max_bytes", MIN_DEP_BYTES,
                                MAX_DEP_BYTES),
    }
    if "trees" in value:
        trees = [validate_dep_tree(t, f"dep_cache.trees[{i}]")
                 for i, t in enumerate(_dep_list(value["trees"], "dep_cache.trees", 0, MAX_DEP_TREES))]
        dirs = [t["dir"] for t in trees]
        if any(a == b or a.startswith(b + "/") or b.startswith(a + "/") for i, a in enumerate(dirs)
               for b in dirs[i + 1:]):
            raise ValueError("dep_cache.trees must not declare overlapping dirs")
        out["trees"] = trees
    return out


def _resource_name(name: Any, label: str) -> str:
    if not isinstance(name, str) or not RESOURCE_NAME_RE.fullmatch(name):
        raise ValueError(f"{label}: resource name must match {RESOURCE_NAME_RE.pattern}; got {_safe_repr(name)}")
    return name


def _unique_env_names(names: Iterable[str], label: str) -> None:
    """Raise when two resource names share one `FACTONIO_RESOURCE_<NAME>` variable (they differ only by case)."""
    seen: dict[str, str] = {}
    for name in names:
        other = seen.setdefault(name.upper(), name)
        if other != name:
            raise ValueError(f"{label}: resource names {other!r} and {name!r} differ only by case")


def validate_host_resources(raw: Any) -> dict[str, tuple[str, ...]]:
    """The owner's ``settings.resources`` as ``{name: slot labels}``: an int ``n >= 1`` is labels ``"0".."n-1"``, a
    list is unique `RESOURCE_LABEL_RE` labels. ``None`` (absent) is ``{}``; anything else raises."""
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError("settings.resources must be a mapping of resource names to slot counts or slot names")
    out: dict[str, tuple[str, ...]] = {}
    for name, spec in raw.items():
        _resource_name(name, "settings.resources")
        if type(spec) is int and spec >= 1:
            out[name] = tuple(str(i) for i in range(spec))
        elif (isinstance(spec, list) and spec and len(set(map(str, spec))) == len(spec)
              and all(isinstance(s, str) and RESOURCE_LABEL_RE.fullmatch(s) for s in spec)):
            out[name] = tuple(spec)
        else:
            raise ValueError(f"settings.resources.{name} must be a positive integer or a list of unique slot names "
                             f"without commas or whitespace; got {_safe_repr(spec)}")
    _unique_env_names(out, "settings.resources")
    return out


def compact_host_resources(resources: Mapping[str, tuple[str, ...]]) -> dict[str, Any]:
    """``settings.resources`` as stored: default numbering (``"0".."n-1"``) as the count ``n``, named slots as a list."""
    return {name: len(labels) if labels == tuple(str(i) for i in range(len(labels))) else list(labels)
            for name, labels in resources.items()}


def validate_resource_claims(raw: Any, label: str) -> dict[str, int]:
    """A hook's ``resources`` claim ``{name: slots >= 1}``, key-sorted: the acquisition order that rules out deadlock
    between hooks claiming several resources."""
    if not isinstance(raw, Mapping) or not raw:
        raise ValueError(f"{label} must be a non-empty mapping of resource names to slot counts")
    out: dict[str, int] = {}
    for name in sorted(raw, key=str):
        count = raw[name]
        if type(count) is not int or count < 1:
            raise ValueError(f"{label}.{_resource_name(name, label)} must be a positive integer; got {_safe_repr(count)}")
        out[_resource_name(name, label)] = count
    _unique_env_names(out, label)
    return out
