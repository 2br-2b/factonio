"""Stdlib-only card stamp patterns, trusted card-header parsing, phase classification and local-status helpers."""

from __future__ import annotations

import json
import re
from typing import Any, Mapping, Optional


# Panel identity (id, rigor, vendor) is parsed independently of the free-form display `model=` label,
# so no label content can make a lane vanish from aggregation.
_PANEL_TAG_RE = re.compile(r"Verification panel: `(vp_[a-z0-9]+)` \(rigor=`([^`\n]+)`, vendor=`([^`\n]+)`")
PANEL_MODEL_RE = re.compile(r", model=`([^\n]*)`\)")
# Arena identity is parsed independently of the free-form `model=` tail (see `_PANEL_TAG_RE`).
ARENA_TAG_RE = re.compile(
    r"- Arena: `(ar_[0-9a-f]{6,32})` \(role=`([^`\n]+)`, target=`([^`\n]+)`(?:, slot=`([^`\n]+)`)?, vendor=`([^`\n]+)`"
)
ARENA_ROLES: tuple[str, ...] = ("candidate", "judge")
# Generated cards stamp both the canonical ``- Workstream Mode:`` field and the ``- Mode:`` line; either parses.
MODE_LINE_RE = re.compile(r"^- (?:Workstream )?Mode: `([a-z]+)`$", re.MULTILINE)
REPORT_LINE_RE = re.compile(r"^- Investigation report path: `([^`\n]+)`$", re.MULTILINE)
# Mode contract headings stamped by `orchestrator.mode_contract_section` (incl. skip_define cards).
MODE_HEADINGS: tuple[tuple[str, str], ...] = (
    ("## Investigation Contract (read-only)", "investigate"),
    ("## Refactor Contract (behavior preservation)", "refactor"),
    ("## Behavior-Preservation Contract (refactor)", "refactor"),
    ("## Performance Contract (benchmark-checklist)", "perf"),
)
# Shared by every `MODE_HEADINGS` heading: text without it holds none of them.
MODE_HEADING_HINT = " Contract ("
REPO_LINE_RE = re.compile(r"^- Repository: `([^`\n]+)`", re.MULTILINE)
# `Unit` stamps: the orchestrator-written backticked line, or a strict single-token line (no prose).
UNIT_STAMP_RE = re.compile(r"^- Unit: `([^`\n]*)`[ \t\r]*$", re.MULTILINE)
UNIT_BARE_RE = re.compile(r"^- Unit: ([^\s`]+)[ \t\r]*$", re.MULTILINE)
# Any level-2 Markdown heading line (`^[ \t]*##(?:[ \t]|$)`, multiline), however indented and whether `##` is
# followed by spaces, a tab or nothing.
# Free-text sections a card body may carry; a body that opens with one has no trusted header at all.
_UNTRUSTED_HEADING_RE = re.compile(
    r"[ \t]*##[ \t]+(?:Request|Unit|Brief|Description|Problem|Instructions|Prior Institutional Memory)", re.IGNORECASE
)
# Evidence keys naming a spawned Code Check / Behavior Check card: canonical first, then legacy.
CODE_TASK_KEYS: tuple[str, ...] = ("verify_code_task_id", "verify_diff_task_id")
BEHAVIOR_TASK_KEYS: tuple[str, ...] = ("verify_behavior_task_id", "verify_blackbox_task_id")
_BEHAVIOR_CARD_KEYS: tuple[str, ...] = (*BEHAVIOR_TASK_KEYS, "behavior_card_id", "blackbox_card_id")


def parse_json_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x) for x in raw]
    if isinstance(raw, str) and raw.strip():
        inner = raw[2:-2]
        # A one-string list without escapes or control characters (``["factonio:build"]``) decodes to that string.
        if raw.startswith('["') and raw.endswith('"]') and len(raw) >= 4 and '"' not in inner and "\\" not in inner \
                and inner.isprintable():
            return [inner]
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(x) for x in parsed]
        except ValueError:
            pass
    return []


def card_header_block(body: Any) -> str:
    """The orchestrator-written card header: everything before the first ``##`` heading after the leading one.

    Card stamps live in this header; free text (``## Request``, ``## Unit``, ``## Brief``, ...) follows it, so
    stamp parsers read only the header and untrusted prose can never forge a stamp. A body that opens with
    such a free-text heading has no header, and non-strings read as ``""`` too. CRLF and bare CR line endings
    are normalized to LF first, so a ``##\\r\\n`` heading ends the header exactly like ``##\\n``.
    """
    if not isinstance(body, str):
        return ""
    text = body.replace("\r\n", "\n").replace("\r", "\n") if "\r" in body else body
    if _UNTRUSTED_HEADING_RE.match(text):
        return ""
    return text[:_first_heading_after_start(text)]


def _first_heading_after_start(text: str) -> int:
    """Start of the first level-2 heading line after the first line (else ``len(text)``) of an LF-only text, found
    by scanning for ``##`` instead of trying a multiline regex at every position.

    One forward pass: every ``rfind`` stays inside the span the preceding ``find`` already scanned, and a failed
    candidate skips to the next line (any later ``##`` on it follows non-blank text), so the work is linear."""
    pos = text.find("\n") + 1  # the first line never holds the cut
    while pos:
        i = text.find("##", pos)
        if i == -1:
            break
        start = text.rfind("\n", pos - 1, i) + 1
        if not text[start:i].strip(" \t") and text[i + 2:i + 3] in ("", " ", "\t", "\n"):
            return start
        pos = text.find("\n", i) + 1
    return len(text)


def parse_panel_tag(body: Any) -> Optional[dict[str, Any]]:
    """Parse the ``- Verification panel: `vp_...` (rigor=..., vendor=..., model=...)`` card header stamp."""
    text = card_header_block(body)
    m = _PANEL_TAG_RE.search(text)
    if not m:
        return None
    model = PANEL_MODEL_RE.match(text, m.end())
    return {
        "panel_id": m.group(1),
        "rigor": m.group(2),
        "vendor": m.group(3),
        "model": model.group(1) if model else None,
    }


def has_pr_metadata(meta: Mapping[str, Any]) -> bool:
    return bool(meta.get("pr_number") or meta.get("published_pr") or meta.get("pr_url"))


KANBAN_UNAVAILABLE = {
    "missing": "kanban.db not found: no local verification recorded.",
    "unreadable": "kanban.db unreadable: local verification cannot be confirmed.",
}


def status_result(**fields: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "verified": False,
        "mode": "none",
        "consensus": "none",
        "reason": "",
        "panel_id": None,
        "base_branch": None,
        "lanes": [],
    }
    base.update(fields)
    return base


def evidence_id(ev: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    """First non-``None`` evidence value among ``keys`` (canonical keys listed before legacy ones)."""
    return next((ev[key] for key in keys if ev.get(key) is not None), None)


def mechanical_checks_row_matches(ev: Mapping[str, Any], *, branch: str, base_branch: str, sha: str) -> bool:
    return (evidence_id(ev, _BEHAVIOR_CARD_KEYS) is None
            and (ev.get("branch"), ev.get("base_branch"), ev.get("head_sha")) == (branch, base_branch, sha))


def phase_passed(cards: list[dict[str, Any]], phase: str) -> bool:
    return any(c["phase"] == phase and c["status"] == "done" and c["verdict"] == "pass" for c in cards)


# Exact precedence order: skills win over titles; first match wins within each table.
# Historical skills and title prefixes (implement, verify-diff, verify-blackbox) classify into the canonical phases.
# The specialist reviewer skill comes first and has no title rule: its title (which names an owner-chosen reviewer)
# is never read, so no reviewer name can make it a built-in check. The Retry-limit assessment comes first in both
# tables, so neither its skill nor its `[assess]` title can classify it as a Build or Verify Card.
_SKILL_PHASE_ORDER: tuple[tuple[str, str], ...] = (
    ("factonio:assess", "assess"),
    ("factonio:verify-specialist", "verify-specialist"),
    ("factonio:verify-diff", "verify-code"),
    ("factonio:verify-code", "verify-code"),
    ("factonio:verify-blackbox", "verify-behavior"),
    ("factonio:verify-behavior", "verify-behavior"),
    ("factonio:define", "define"),
    ("factonio:design", "design"),
    ("factonio:implement", "build"),
    ("factonio:build", "build"),
)
_TITLE_PHASE_RULES: tuple[tuple[str, Optional[str], str], ...] = (
    ("[assess]", None, "assess"),
    ("[define]", "definition:", "define"),
    ("[design]", "design:", "design"),
    ("[verify:diff]", "diff check", "verify-code"),
    ("[verify:code]", "code check", "verify-code"),
    ("[verify:blackbox]", "black-box", "verify-behavior"),
    ("[verify:behavior]", "behavior check", "verify-behavior"),
    ("[implement]", None, "build"),
    ("[build]", None, "build"),
)


_SPECIALIST_STAMP_RE = re.compile(
    r"^- Specialist reviewer: `([a-z][a-z0-9-]{0,39})` \(role=`(required|advisory)`, policy=`([0-9a-f]{64}|none)`, "
    r"brief=`([0-9a-f]{64})`\)[ \t]*$", re.MULTILINE)


def specialist_stamp_line(reviewer_id: str, role: str, policy_revision: Optional[str], brief_sha256: str) -> str:
    """The ``- Specialist reviewer: ...`` card header stamp; ``ValueError`` unless `parse_specialist_stamp` reads it
    back exactly (so a writer can never emit a stamp the readers would drop)."""
    line = (f"- Specialist reviewer: `{reviewer_id}` (role=`{role}`, policy=`{policy_revision or 'none'}`, "
            f"brief=`{brief_sha256}`)\n")
    parsed = parse_specialist_stamp(line)
    if parsed != {"reviewer_id": reviewer_id, "role": role, "policy_revision": policy_revision,
                  "brief_sha256": brief_sha256}:
        raise ValueError("specialist stamp fields must be a reviewer id, a role, a 64-hex revision or None, "
                         "and a 64-hex brief digest")
    return line


def parse_specialist_stamp(body: Any) -> Optional[dict[str, Any]]:
    """The one ``- Specialist reviewer:`` stamp of the trusted card header, else ``None`` (none, or more than one).

    Only `card_header_block` is read: the reviewer brief is rendered after the header, so its text cannot forge one.
    """
    found = _SPECIALIST_STAMP_RE.findall(card_header_block(body))
    if len(found) != 1:
        return None
    reviewer_id, role, policy, brief = found[0]
    return {"reviewer_id": reviewer_id, "role": role, "policy_revision": None if policy == "none" else policy,
            "brief_sha256": brief}


def classify_phase(task: dict[str, Any]) -> str:
    """Classify a Factonio Kanban card into its pipeline phase."""
    skill_set = {s.lower() for s in parse_json_list(task.get("skills"))}
    for skill, phase in _SKILL_PHASE_ORDER:
        if skill in skill_set:
            return phase
    title = str(task.get("title") or "").lower()
    for prefix, needle, phase in _TITLE_PHASE_RULES:
        if title.startswith(prefix) or (needle is not None and needle in title):
            return phase
    return "other"
