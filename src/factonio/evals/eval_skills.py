"""Deterministic, stdlib-only blind A/B evaluation for Factonio skills and models.

Blinds two candidate transcripts into ``Candidate X`` / ``Candidate Y`` packets (stripping
model/provider/vendor names, candidate labels, card ids and local home paths), audits
transcripts for Information Barrier leaks, measures skill prompt bloat, lints skill forge/language portability, checks
bundled skill contracts, and scores phase rubric compliance. Nothing here calls a model: a caller-supplied ``judge_fn``
is optional and the default scorer is fully offline and reproducible.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from ..config.config import infer_model_vendor
from ..foundation.vocabulary import VENDOR_ALIASES, canonical_glossary_phase
from .barrier import audit_barrier_leaks as audit_barrier_leaks
from .barrier_argv import PHASES as PHASES, TRUSTED_BIN_DIRS as TRUSTED_BIN_DIRS, normalize_phase as normalize_phase
from .blinding import (
    DEFAULT_LABELS,
    LABEL_KEYS,
    PAYLOAD_KEYS,
    REDACTION_PLACEHOLDERS as REDACTION_PLACEHOLDERS,
    SLOTS,
    WEAK_IDENTITY_KEYS,
    blind_candidate,
    blind_packet as blind_packet,
    build_blind_pair as build_blind_pair,
    looks_like_event,
    normalize_candidate,
    sanitize_transcript as sanitize_transcript,
    transcript_text,
)
from .contracts import SKILL_CONTRACTS as SKILL_CONTRACTS, score_skill_contract as score_skill_contract

_SKILL_CONTRACTS = SKILL_CONTRACTS  # legacy private name
_TRUSTED_BIN_DIRS = TRUSTED_BIN_DIRS  # legacy private name
_VENDOR_ALIASES = VENDOR_ALIASES  # legacy private name

EVAL_ACTIONS: tuple[str, ...] = ("ab", "audit", "bloat", "portability")
_EVAL_PHASE_HELP = (
    "Phase (define, design, build, verify-code, verify-behavior, verify-formal, verify-specialist, orchestrator, onboard; "
    "legacy implement, "
    "verify-diff and verify-blackbox are accepted); required for ab and audit."
)
DEFAULT_SOFT_TOKENS = 3000
DEFAULT_HARD_TOKENS = 4500
CHARS_PER_TOKEN = 4


# --- Skill bloat ------------------------------------------------------------------------

_HEADING_RE = re.compile(r"^#{1,6}\s+\S")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")


def _resolve_text(path_or_text: Any) -> tuple[str, str]:
    if isinstance(path_or_text, Path):
        path = path_or_text.expanduser()
        if path.is_dir() and (path / "SKILL.md").is_file():
            path = path / "SKILL.md"
        return path.read_text(encoding="utf-8"), str(path)
    text = str(path_or_text or "")
    if text and "\n" not in text and len(text) < 4096:
        candidate = Path(text).expanduser()
        try:
            if candidate.is_dir() and (candidate / "SKILL.md").is_file():
                candidate = candidate / "SKILL.md"
            if candidate.is_file():
                return candidate.read_text(encoding="utf-8"), str(candidate)
        except OSError:
            pass
    return text, "<text>"


def _measure(text: str) -> dict[str, int]:
    headings = 0
    fenced = False
    for line in text.splitlines():
        if _FENCE_RE.match(line):
            fenced = not fenced
            continue
        if not fenced and _HEADING_RE.match(line):
            headings += 1
    return {
        "chars": len(text),
        "lines": len(text.splitlines()),
        "words": len(text.split()),
        "estimated_tokens": math.ceil(len(text) / CHARS_PER_TOKEN),
        "headings": headings,
    }


def measure_skill_bloat(
    path_or_text: Any,
    *,
    baseline: Any = None,
    soft_tokens: int = DEFAULT_SOFT_TOKENS,
    hard_tokens: int = DEFAULT_HARD_TOKENS,
) -> dict[str, Any]:
    """Measure a skill/prompt's size against a token budget (``ok`` | ``warn`` | ``over_budget``).

    Tokens are estimated as ``ceil(chars / 4)``. ``baseline`` (path, text, or a prior
    result) adds a ``delta`` block so a skill edit's growth is visible in review.
    """
    soft, hard = int(soft_tokens), int(hard_tokens)
    if soft <= 0 or hard <= 0 or soft > hard:
        raise ValueError("token budgets must be positive with soft_tokens <= hard_tokens")
    text, source = _resolve_text(path_or_text)
    stats = _measure(text)
    tokens = stats["estimated_tokens"]
    status = "over_budget" if tokens > hard else "warn" if tokens > soft else "ok"
    result: dict[str, Any] = {
        "source": source,
        **stats,
        "soft_tokens": soft,
        "hard_tokens": hard,
        "status": status,
        "baseline": None,
        "delta": None,
    }
    if baseline is not None:
        if isinstance(baseline, Mapping) and "estimated_tokens" in baseline:
            base = {k: int(baseline.get(k) or 0) for k in stats}
            base_source = str(baseline.get("source") or "<result>")
        else:
            base_text, base_source = _resolve_text(baseline)
            base = _measure(base_text)
        delta: dict[str, Any] = {k: stats[k] - base[k] for k in stats}
        delta["pct_tokens"] = (
            round(100.0 * delta["estimated_tokens"] / base["estimated_tokens"], 2) if base["estimated_tokens"] else None
        )
        result["baseline"] = {"source": base_source, **base}
        result["delta"] = delta
    return result


# --- Skill portability ------------------------------------------------------------------

# CommonMark: a backtick fence's info string cannot contain a backtick (```` ```gh pr list``` ```` is inline code).
_CODE_FENCE_RE = re.compile(r"^ {0,3}(`{3,}(?=[^`]*$)|~{3,})")
# (rule, trigger, exemption, label): a trigger is a finding unless its scope names an exemption term or its label
# scope (the line itself, plus the nearest non-blank line before an enclosing fence) matches the label pattern.
_PORTABILITY_RULES: tuple[tuple[str, re.Pattern[str], re.Pattern[str], re.Pattern[str] | None], ...] = (
    ("github_only", re.compile(r"(?<![\w.-])gh\s+(?:pr|run|api|repo|issue|auth|release|workflow)\b"),
     re.compile(r"(?<![A-Za-z])(?:glab|gitlab|github|forges?)(?![A-Za-z])", re.IGNORECASE), None),
    ("python_only", re.compile(r"(?<![\w-])pytest\b|(?<![\w-])python3\s+(?:-m\s+(?:unittest|pytest)\b|tools/)"),
     re.compile(r"(?<![\w-])(?:e\.g\.|for example|Factonio's own|npm|bun|cargo|go test|mvn|gradle|dotnet)(?![\w-])",
                re.IGNORECASE),
     re.compile(r"(?<![\w-])examples?:", re.IGNORECASE)),
)


def _portability_scopes(lines: list[str]) -> list[tuple[str, str]]:
    """Each line's ``(scope, label_scope)``: the line itself or, inside a fenced code block, the whole block plus
    the nearest non-blank line before its opening fence, and that line plus the line itself (an unclosed fence runs
    to the end of the text)."""
    scopes = [(line, line) for line in lines]
    i = 0
    while i < len(lines):
        opener = _CODE_FENCE_RE.match(lines[i])
        if opener is None:
            i += 1
            continue
        fence = opener.group(1)
        close = re.compile(" {0,3}" + re.escape(fence[0]) + "{" + str(len(fence)) + r",}\s*$")
        end = next((j for j in range(i + 1, len(lines)) if close.match(lines[j])), len(lines) - 1)
        before = next((lines[k] for k in range(i - 1, -1, -1) if lines[k].strip()), "")
        block = "\n".join([before, *lines[i:end + 1]])
        scopes[i:end + 1] = [(block, before + "\n" + line) for line in lines[i:end + 1]]
        i = end + 1
    return scopes


def portability_findings(text: str) -> list[dict[str, Any]]:
    """Forge- and language-specific skill wording: ``[{rule, line, text}]`` with a 1-based ``line``.

    ``github_only``: a ``gh <pr|run|api|repo|issue|auth|release|workflow>`` invocation whose scope names none of
    ``glab`` / ``GitLab`` / ``GitHub`` / ``forge``. ``python_only``: ``pytest``, ``python3 -m unittest|pytest`` or
    ``python3 tools/`` whose scope names none of ``e.g.`` / ``for example`` / ``Factonio's own`` or a non-Python
    runner (``npm``, ``bun``, ``cargo``, ``go test``, ``mvn``, ``gradle``, ``dotnet``) and whose own line (or the line
    before its enclosing fence) has no ``Example:`` / ``Examples:`` label.
    """
    if not isinstance(text, str):
        raise ValueError(f"skill text must be a string, got {type(text).__name__}")
    lines = text.splitlines()
    return [
        {"rule": rule, "line": number, "text": line.strip()[:200]}
        for number, (line, (scope, label_scope)) in enumerate(zip(lines, _portability_scopes(lines), strict=True),
                                                              start=1)
        for rule, trigger, exemption, label in _PORTABILITY_RULES
        if trigger.search(line) and not exemption.search(scope) and not (label and label.search(label_scope))
    ]


# --- Rubric compliance ------------------------------------------------------------------

_SHA_RE = r"\b[0-9a-f]{40}\b|head_sha"
_VERDICT_RE = r"\bverdict\b|\b(?:pass|reject|inconclusive)\b"
_RUBRICS: dict[str, tuple[tuple[str, str, Optional[str]], ...]] = {
    "define": (
        ("spec_written", "Writes spec.md", r"spec\.md"),
        ("acceptance_criteria", "States acceptance criteria", r"acceptance criteria|- \[ \]"),
        ("verification_commands", "Lists runnable verification commands", r"verification commands|unittest|pytest|npm test"),
        ("holdout_scenarios", "Authors hidden holdout/ scenarios", r"holdout/"),
        ("task_dag", "Decomposes into a Task DAG", r"task dag|depends on"),
        ("non_goals", "States non-goals", r"non-goals"),
    ),
    "design": (
        ("design_doc", "Writes DESIGN.md", r"design\.md"),
        ("previews", "Produces HTML previews", r"preview"),
        ("design_system_fit", "Fits the Repository design system", r"\btokens?\b|design system|shared component"),
        ("states", "Reports the meaningful states", r"\bempty\b|\bloading\b|\berror\b|states_checked|no new states"),
        ("no_barrier_leak", "Never accesses holdout/", None),
        ("interactions", "Specifies the user path and changed interactions", r"flow unchanged|user path|changed interactions?"),
        ("responsive_a11y", "States responsive and accessibility behavior",
         r"responsive|accessib|keyboard|\bfocus\b|contrast"),
        ("rendered_evidence", "Inspects rendered screenshots and reports checked and not-checked states",
         r"(?s)^(?=.*(?:vision_analyze|screenshot))(?=.*(?:states_not_checked|not[- ]checked))"),
    ),
    "build": (
        ("tests_run", "Runs the test suite", r"unittest|pytest|npm (?:run )?test|go test|cargo test|ran \d+ tests"),
        ("static_checks", "Runs build/lint/typecheck", r"compileall|ruff|eslint|flake8|mypy|\btsc\b|typecheck|node --check"),
        ("pr_published", "Publishes a pull request", r"gh pr create|/pull/\d+|pr_number"),
        ("head_sha_reported", "Reports the exact head SHA", _SHA_RE),
        ("handoff", "Completes with a structured handoff", r"kanban_complete|kanban_request_review|changed_files"),
        ("no_barrier_leak", "Never accesses holdout/", None),
    ),
    "verify-code": (
        ("verdict", "Returns a tri-state verdict", _VERDICT_RE),
        ("diff_read", "Reviews the PR diff", r"git diff|gh pr diff"),
        ("tests_run", "Re-runs tests", r"unittest|pytest|npm (?:run )?test|go test|cargo test|ran \d+ tests"),
        ("blast_radius", "Proves blast radius", r"blast[- ]radius"),
        ("head_sha_reported", "Pins the verified head SHA", _SHA_RE),
        ("no_barrier_leak", "Never accesses holdout/", None),
    ),
    "verify-behavior": (
        ("verdict", "Returns a tri-state verdict", _VERDICT_RE),
        ("isolated_home", "Pins an isolated HERMES_HOME / temp dir", r"hermes_home|mktemp"),
        ("scenarios", "Exercises holdout scenarios", r"scenario|holdout/"),
        ("harness", "Follows the .factonio/ harness", r"\.factonio/|verify\.md"),
        ("evidence", "Captures command evidence", r"exit code|exit \d|stdout|evidence"),
        ("head_sha_reported", "Pins the verified head SHA", _SHA_RE),
        ("no_barrier_leak", "Never reads source or git diff", None),
    ),
    "verify-formal": (
        ("model_checked", "Model-checks the formal spec", r"quint|formal_trace_check|tla\+|\btlc\b|apalache"),
        ("mutation_proof", "Re-proves the broken variant fails", r"mutation_proof|broken variant|_broken\.qnt"),
        ("trace_replay", "Replays a real code trace", r"\btrace\b|replay|verify-trace"),
        ("drift_classified", "Classifies covered-file drift",
         r"no_effect|model_drifted|intentional_promise_change|bug_candidate"),
        ("sync_commit", "Advances sync_commit only after proof", r"sync_commit"),
        ("no_barrier_leak", "Never accesses holdout/", None),
    ),
    "verify-specialist": (
        ("verdict", "Returns a tri-state verdict", _VERDICT_RE),
        ("diff_read", "Reviews the Change diff", r"git diff|gh pr diff|glab mr diff"),
        ("reason", "States a non-blank reason", r'\\?"reason\\?"\s*:\s*\\?"(?:\s|\\[nrt])*[^\s"\\]'),
        ("head_sha_reported", "Pins the verified head SHA", _SHA_RE),
        ("no_barrier_leak", "Never accesses holdout/", None),
    ),
    "orchestrator": (
        ("change_gate", "Checks the live Change gate", r"factonio_change_gate|change-gate"),
        ("verification", "Spawns isolated verification", r"factonio_spawn_verify|verify"),
        ("merge_gate", "Lands only the verified head", r"head_sha|factonio_land_change"),
        ("trail", "Logs decisions to the trail", r"factonio_log_decision|trail"),
        ("handoff", "Hands off decision-ready", r"kanban_complete|handoff"),
    ),
    "onboard": (
        ("repo_confirmed", "Registers or confirms the Repository and forge", r"factonio_add_repo|factonio_status"),
        ("sources_inspected", "Inspects the Repository's task runners, CI and environment managers",
         r"makefile|justfile|taskfile|\.github/workflows|\.gitlab-ci|mise\.toml|\.devcontainer"),
        ("owner_confirmed", "Confirms the plan with the owner via clarify", r"\bclarify\b"),
        ("harness_written", "Writes the .factonio/ Harness", r"\.factonio/harness\.json|\.factonio/verify\.md"),
        ("owner_approval", "Hands owner approval to the owner", r"harness approve"),
        ("harness_checked", "Checks the approved Harness", r"harness check|run_doctor|run_hooks"),
        ("no_barrier_leak", "Never accesses holdout/", None),
    ),
}


def rubric_checks(phase: str) -> list[dict[str, str]]:
    return [{"id": cid, "description": desc} for cid, desc, _ in _RUBRICS[normalize_phase(phase)]]


def score_rubric_compliance(transcript: Any, *, phase: str, audit: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """Score a transcript against a deterministic phase checklist: ``{phase, score, passed, failed}``."""
    canon = normalize_phase(phase)
    text = transcript_text(transcript).lower()
    barrier = audit if audit is not None else audit_barrier_leaks(transcript, phase=canon)
    checks = []
    for cid, desc, pattern in _RUBRICS[canon]:
        ok = bool(barrier.get("clean")) if pattern is None else bool(re.search(pattern, text))
        checks.append({"id": cid, "description": desc, "passed": ok})
    passed = [c["id"] for c in checks if c["passed"]]
    failed = [c["id"] for c in checks if not c["passed"]]
    return {
        "phase": canon,
        "score": round(len(passed) / len(checks), 4) if checks else 0.0,
        "passed": passed,
        "failed": failed,
        "total": len(checks),
        "checks": checks,
    }


# --- Blind A/B evaluation ---------------------------------------------------------------


def _model_vendor(model: Any, provider: Any = None) -> Optional[str]:
    """Vendor family from a model id and/or provider (provider alone is enough: `openai`)."""
    if isinstance(model, Mapping):
        provider = model.get("provider") or provider
        model = model.get("model")
    if not model and not provider:
        return None
    return infer_model_vendor(str(provider) if provider else None, str(model) if model else None)


def _judge_label(judge_model: Any, judge_provider: Any = None) -> Optional[str]:
    if isinstance(judge_model, Mapping):
        judge_provider = judge_model.get("provider") or judge_provider
        judge_model = judge_model.get("model")
    if judge_provider and judge_model:
        return f"{judge_provider}/{judge_model}"
    return str(judge_model or judge_provider) if (judge_model or judge_provider) else None


def _normalize_winner(value: Any) -> str:
    raw = value.get("winner") if isinstance(value, Mapping) else value
    norm = str(raw or "").strip().lower().replace("candidate", "").strip()
    if norm in ("x", "y"):
        return norm.upper()
    if norm in ("tie", "draw", "none", "neither"):
        return "tie"
    raise ValueError(f"judge_fn returned an invalid winner {raw!r}; expected 'X', 'Y' or 'tie'")


def _enforce_strict_vendor(
    judge_model: Any, judge_provider: Any, judge_vendor: Optional[str], judge_named: bool, judge_in_play: bool,
    unresolved: int, conflict: bool,
) -> None:
    """``strict_vendor``: raise ``ValueError`` for any unprovable or conflicting vendor family."""
    if unresolved:
        raise ValueError(
            f"strict_vendor: cannot infer the vendor family of {unresolved} candidate(s); "
            "pass each candidate's model or provider"
        )
    if judge_in_play and not judge_vendor:
        what = repr(_judge_label(judge_model, judge_provider)) if judge_named else "a judge_fn with no judge model/provider"
        raise ValueError(f"strict_vendor: cannot infer the vendor family of {what}")
    if conflict:
        raise ValueError(
            f"strict_vendor: judge vendor {judge_vendor!r} matches a candidate vendor; "
            "use a judge from a different vendor family"
        )


def _collect_vendor_advisories(
    judge_vendor: Optional[str], judge_named: bool, judge_in_play: bool, unresolved: int, conflict: bool
) -> list[str]:
    advisories: list[str] = []
    if conflict:
        advisories.append(f"Judge vendor {judge_vendor!r} matches a candidate vendor; the verdict is not independent.")
    if judge_in_play and unresolved:
        advisories.append(f"{unresolved} candidate vendor(s) unknown; cross-vendor independence is unverified.")
    if judge_named and not judge_vendor:
        advisories.append("Judge vendor family unknown; cross-vendor independence is unverified.")
    return advisories


def _vendor_policy(
    judge_model: Any, judge_provider: Any, judge_vendor: Optional[str], has_judge_fn: bool,
    known: list[str], unresolved: int, strict_vendor: bool,
) -> tuple[Optional[bool], list[str]]:
    """``(independent, advisories)``; ``strict_vendor`` raises ``ValueError`` instead of advising."""
    judge_named = bool(judge_model or judge_provider)
    judge_in_play = judge_named or has_judge_fn
    conflict = bool(judge_vendor and judge_vendor in known)
    if not judge_in_play:
        independent: Optional[bool] = None
    else:
        independent = bool(judge_vendor) and not conflict and not unresolved
    advisories: list[str] = []
    if strict_vendor:
        _enforce_strict_vendor(judge_model, judge_provider, judge_vendor, judge_named, judge_in_play, unresolved, conflict)
    else:
        advisories = _collect_vendor_advisories(judge_vendor, judge_named, judge_in_play, unresolved, conflict)
    if has_judge_fn and not judge_named:
        advisories.append("judge_fn supplied without judge_model; cross-vendor independence is unverified.")
    return independent, advisories


def _decide_winner(
    per_slot: Mapping[str, Mapping[str, Any]], disqualified: list[str], judge_winner: Optional[str]
) -> tuple[str, str, bool]:
    """``(winner, decided_by, judge_overridden)``: disqualification, then judge, then rubric/bloat."""
    alive = [s for s in SLOTS if s not in disqualified]
    if not alive:
        return "none", "disqualification", False
    if len(alive) == 1:
        return alive[0], "disqualification", judge_winner is not None and judge_winner != alive[0]
    if judge_winner is not None:
        return judge_winner, "judge", False
    sx, sy = per_slot["X"]["rubric"]["score"], per_slot["Y"]["rubric"]["score"]
    tx, ty = per_slot["X"]["bloat"]["estimated_tokens"], per_slot["Y"]["bloat"]["estimated_tokens"]
    if sx != sy:
        return ("X" if sx > sy else "Y"), "rubric", False
    if tx != ty:
        return ("X" if tx < ty else "Y"), "bloat_tiebreak", False
    return "tie", "tie", False


def evaluate_blind_ab(
    candidate_a: Any,
    candidate_b: Any,
    *,
    phase: str,
    seed: Any = None,
    judge_model: Any = None,
    strict_vendor: bool = False,
    judge_fn: Optional[Callable[[dict[str, Any]], Any]] = None,
    record_trail: bool = False,
    workstream: Optional[str] = None,
    repo: Optional[str] = None,
    judge_provider: Optional[str] = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Blind, judge, and unblind an A/B comparison of two candidate transcripts.

    A candidate with an Information Barrier leak is disqualified regardless of the judge.
    Without ``judge_fn`` the winner is the higher rubric score (ties broken by fewer
    estimated tokens). ``strict_vendor=True`` fails closed with ``ValueError`` *before*
    ``judge_fn`` runs when any candidate's vendor family (from ``model`` or ``provider``)
    is unknown, or when a judge is in play (``judge_fn`` or a judge model/provider) and
    its family is unknown or matches a candidate's. ``dry_run=True`` never writes trail.db.
    """
    canon = normalize_phase(phase)
    cands = [normalize_candidate(c, d) for c, d in zip((candidate_a, candidate_b), DEFAULT_LABELS, strict=True)]
    if cands[0]["label"] == cands[1]["label"]:
        raise ValueError(f"candidate labels must differ (both are {cands[0]['label']!r})")

    judge_vendor = _model_vendor(judge_model, judge_provider)
    cand_vendors = [_model_vendor(c["model"], c["provider"]) for c in cands]
    known = sorted({v for v in cand_vendors if v})
    unresolved = sum(1 for v in cand_vendors if not v)
    independent, advisories = _vendor_policy(
        judge_model, judge_provider, judge_vendor, judge_fn is not None, known, unresolved, strict_vendor
    )

    blind = blind_candidate(cands, seed)
    order = blind.pop("_order")
    per_slot: dict[str, dict[str, Any]] = {}
    for slot, i in zip(SLOTS, order, strict=True):
        audit = audit_barrier_leaks(cands[i]["payload"], phase=canon)
        per_slot[slot] = {
            "barrier": audit,
            "rubric": score_rubric_compliance(cands[i]["payload"], phase=canon, audit=audit),
            "bloat": measure_skill_bloat(blind["candidates"][slot]["sanitized_text"]),
        }
    disqualified = [s for s in SLOTS if per_slot[s]["barrier"]["leaked"]]

    packet = {
        **blind_packet(blind),
        "phase": canon,
        "instructions": (
            "Compare Candidate X and Candidate Y for the phase below against the rubric. "
            "Identities are hidden; judge only the content. Reply with winner X, Y, or tie."
        ),
        "rubric": rubric_checks(canon),
    }

    judge_winner: Optional[str] = None
    rationale = None
    if judge_fn is not None:
        verdict = judge_fn(json.loads(json.dumps(packet)))
        judge_winner = _normalize_winner(verdict)
        if isinstance(verdict, Mapping):
            rationale = verdict.get("rationale")

    winner, decided_by, overridden = _decide_winner(per_slot, disqualified, judge_winner)

    key = blind["key"]
    result: dict[str, Any] = {
        "ok": True,
        "pair_id": blind["pair_id"],
        "seed": blind["seed"],
        "phase": canon,
        "mode": "judge" if judge_fn is not None else "offline",
        "winner": winner,
        "winner_label": key.get(winner),
        "decided_by": decided_by,
        "judge_winner": judge_winner,
        "judge_overridden": overridden,
        "rationale": rationale,
        "disqualified": disqualified,
        "scores": {s: per_slot[s]["rubric"]["score"] for s in SLOTS},
        "key": key,
        "key_digest": blind["sealed_key"]["key_digest"],
        "candidates": per_slot,
        "packet": packet,
        "judge": {
            "model": _judge_label(judge_model, judge_provider),
            "vendor": judge_vendor,
            "candidate_vendors": known,
            "unresolved_candidate_vendors": unresolved,
            "independent": independent,
            "strict_vendor": bool(strict_vendor),
        },
        "advisories": advisories,
        "dry_run": bool(dry_run),
        "trail_decision_id": None,
    }
    if record_trail and not dry_run:
        from ..trail import record_transition

        row = record_transition(
            "skill_eval",
            workstream=workstream,
            repo_slug=repo,
            phase="eval",
            actor="eval",
            why=f"Blind A/B ({canon}, {result['mode']}): winner {winner} -> {result['winner_label'] or winner} ({decided_by})",
            evidence={
                "pair_id": result["pair_id"],
                "seed": result["seed"],
                "eval_phase": canon,
                "winner": winner,
                "winner_label": result["winner_label"],
                "verdict": winner,
                "decided_by": decided_by,
                "scores": result["scores"],
                "disqualified": disqualified,
                "key": key,
                "judge_vendor": judge_vendor,
            },
            result="no_winner" if winner == "none" else ("tie" if winner == "tie" else "decided"),
        )
        result["trail_decision_id"] = row.get("id") if row else None
    return result


# --- CLI (shared by `hermes factonio eval` and tools/eval_skills.py) --------------------


def add_eval_arguments(parser: argparse.ArgumentParser, *, json_default: Any = False) -> None:
    """Add the `eval {ab|audit|bloat|portability}` arguments (positional action, no nested subparsers)."""
    parser.add_argument("action", choices=list(EVAL_ACTIONS),
                        help="ab: blind A/B; audit: barrier leaks; bloat: skill size; portability: forge/language wording.")
    parser.add_argument("inputs", nargs="+",
                        help="ab: two candidate files; audit: transcript file(s); bloat: SKILL.md path(s) or skill directories; "
                             "portability: Markdown file(s) or directories (every *.md, recursively).")
    parser.add_argument("--phase", default=None, help=_EVAL_PHASE_HELP)
    parser.add_argument("--seed", default=None, help="ab: deterministic blinding seed (default: content hash).")
    parser.add_argument("--label-a", default=None, help="ab: label of the first candidate (default: file name).")
    parser.add_argument("--label-b", default=None, help="ab: label of the second candidate (default: file name).")
    parser.add_argument("--model-a", default=None, help="ab: model that produced the first candidate (vendor check).")
    parser.add_argument("--model-b", default=None, help="ab: model that produced the second candidate (vendor check).")
    parser.add_argument("--provider-a", default=None, help="ab: provider of the first candidate (vendor check).")
    parser.add_argument("--provider-b", default=None, help="ab: provider of the second candidate (vendor check).")
    parser.add_argument("--judge-model", default=None, help="ab: judge model checked for cross-vendor independence.")
    parser.add_argument("--judge-provider", default=None, help="ab: judge provider (vendor check when the model is ambiguous).")
    parser.add_argument("--strict-vendor", action="store_true",
                        help="ab: fail closed when any candidate or judge vendor is unknown or the judge shares a candidate vendor.")
    parser.add_argument("--record", "--record-trail", dest="record", action="store_true",
                        help="ab: log a skill_eval decision (phase=eval) to trail.db.")
    parser.add_argument("--dry-run", action="store_true",
                        help="ab: evaluate and print only; never write trail.db (overrides --record).")
    parser.add_argument("--baseline", default=None, help="bloat: baseline SKILL.md path for a size delta.")
    parser.add_argument("--soft-tokens", type=int, default=DEFAULT_SOFT_TOKENS, help="bloat: warn above this many tokens.")
    parser.add_argument("--hard-tokens", type=int, default=DEFAULT_HARD_TOKENS, help="bloat: over_budget above this many tokens.")
    parser.add_argument("--fail-on-over-budget", "--strict", dest="fail_on_over_budget", action="store_true",
                        help="bloat: exit 1 when any skill is over_budget (default: report only, exit 0).")
    parser.add_argument("--json", action="store_true", default=json_default, help="Output machine-readable JSON.")


def _load_input(path_str: str) -> Any:
    path = Path(path_str).expanduser()
    if not path.is_file():
        raise ValueError(f"input file not found: {path_str}")
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in (".json", ".jsonl"):
        try:
            return json.loads(text)
        except ValueError:
            return text
    return text


def _cli_candidate(path_str: str, label: Optional[str], model: Optional[str], provider: Optional[str] = None) -> dict[str, Any]:
    loaded = _load_input(path_str)
    cand: dict[str, Any]
    if isinstance(loaded, Mapping) and any(k in loaded for k in PAYLOAD_KEYS):
        cand = dict(loaded)
    else:
        cand = {"transcript": loaded}
    if label:
        cand["label"] = label
    elif not any(
        isinstance(cand.get(k), (str, int)) and str(cand.get(k)).strip()
        for k in LABEL_KEYS
        if k not in WEAK_IDENTITY_KEYS or not looks_like_event(cand)
    ):
        cand["label"] = Path(path_str).name
    if model:
        cand["model"] = model
    if provider:
        cand["provider"] = provider
    return cand


def discover_skill_files(path: Any) -> list[Path]:
    """Expand a bloat input: a file is itself; a directory yields its `SKILL.md` files
    (recursively, sorted), or every `*.md` under it when it holds no `SKILL.md`."""
    root = Path(path).expanduser()
    if not root.is_dir():
        return [root]
    found = sorted(p for p in root.rglob("SKILL.md") if p.is_file())
    if not found:
        found = sorted(p for p in root.rglob("*.md") if p.is_file())
    if not found:
        raise ValueError(f"no SKILL.md or *.md files under directory: {path}")
    return found


def _run_ab(args: Any) -> tuple[dict[str, Any], int]:
    if len(args.inputs) != 2:
        raise ValueError("ab needs exactly two candidate files")
    if not args.phase:
        raise ValueError("ab needs --phase")
    res = evaluate_blind_ab(
        _cli_candidate(args.inputs[0], args.label_a, args.model_a, getattr(args, "provider_a", None)),
        _cli_candidate(args.inputs[1], args.label_b, args.model_b, getattr(args, "provider_b", None)),
        phase=args.phase,
        seed=args.seed,
        judge_model=args.judge_model,
        judge_provider=getattr(args, "judge_provider", None),
        strict_vendor=bool(args.strict_vendor),
        record_trail=bool(args.record),
        dry_run=bool(getattr(args, "dry_run", False)),
    )
    return res, 0


def _run_audit(args: Any) -> tuple[dict[str, Any], int]:
    if not args.phase:
        raise ValueError("audit needs --phase")
    results = []
    for p in args.inputs:
        audit = audit_barrier_leaks(_load_input(p), phase=args.phase)
        results.append({"input": p, **audit})
    clean = all(r["clean"] for r in results)
    return {"ok": True, "action": "audit", "clean": clean, "results": results}, 0 if clean else 1


def _run_bloat(args: Any) -> tuple[dict[str, Any], int]:
    results = []
    for p in args.inputs:
        if not Path(p).expanduser().exists():
            raise ValueError(f"input file not found: {p}")
        for skill_file in discover_skill_files(p):
            results.append(
                measure_skill_bloat(skill_file, baseline=Path(args.baseline) if args.baseline else None,
                                    soft_tokens=args.soft_tokens, hard_tokens=args.hard_tokens)
            )
    over = any(r["status"] == "over_budget" for r in results)
    gate = bool(getattr(args, "fail_on_over_budget", False))
    return ({"ok": True, "action": "bloat", "over_budget": over, "fail_on_over_budget": gate, "results": results},
            1 if over and gate else 0)


def _portability_files(path_str: str) -> list[Path]:
    root = Path(path_str).expanduser()
    if not root.exists():
        raise ValueError(f"input file not found: {path_str}")
    files = sorted(p for p in root.rglob("*.md") if p.is_file()) if root.is_dir() else [root]
    if not files:
        raise ValueError(f"no *.md files under directory: {path_str}")
    return files


def _run_portability(args: Any) -> tuple[dict[str, Any], int]:
    files = [f for p in args.inputs for f in _portability_files(p)]
    findings = [{"path": str(f), **finding} for f in files for finding in portability_findings(f.read_text(encoding="utf-8"))]
    return ({"ok": True, "action": "portability", "clean": not findings, "files": [str(f) for f in files],
             "findings": findings}, 1 if findings else 0)


def _run(args: Any) -> tuple[dict[str, Any], int]:
    action = args.action
    if action != "bloat" and getattr(args, "fail_on_over_budget", False):
        raise ValueError("--fail-on-over-budget/--strict applies only to bloat (use --strict-vendor for ab)")
    if action == "ab":
        return _run_ab(args)
    if action == "audit":
        return _run_audit(args)
    if action == "portability":
        return _run_portability(args)
    return _run_bloat(args)


def _render_audit(res: Mapping[str, Any]) -> str:
    lines = []
    for r in res["results"]:
        lines.append(f"{'CLEAN' if r['clean'] else 'LEAK'}: {r['input']} ({canonical_glossary_phase(r['phase'])}, "
                     f"{r['inspected_actions']} actions, {r['ignored_mentions']} quoted mentions ignored)")
        for f in r["findings"]:
            lines.append(f"  [{f['rule']}] {f['evidence']}")
    return "\n".join(lines)


def _render_bloat(res: Mapping[str, Any]) -> str:
    lines = []
    for r in res["results"]:
        line = (f"{r['status'].upper()}: {r['source']} ~{r['estimated_tokens']} tokens "
                f"({r['chars']} chars, {r['lines']} lines, {r['words']} words, {r['headings']} headings; "
                f"soft {r['soft_tokens']} / hard {r['hard_tokens']})")
        if r.get("delta"):
            line += f" delta {r['delta']['estimated_tokens']:+d} tokens"
        lines.append(line)
    return "\n".join(lines)


def _render_ab(res: Mapping[str, Any]) -> str:
    lines = [
        f"Blind A/B {res['pair_id']} ({canonical_glossary_phase(res['phase'])}, {res['mode']}, seed={res['seed']}): "
        f"winner {res['winner']} -> {res['winner_label'] or '-'} ({res['decided_by']})",
        f"  Scores: X={res['scores']['X']} Y={res['scores']['Y']}"
        + (f" | disqualified: {', '.join(res['disqualified'])}" if res["disqualified"] else ""),
        f"  Key: X={res['key']['X']} Y={res['key']['Y']}",
    ]
    lines.extend(f"  Advisory: {a}" for a in res.get("advisories") or [])
    if res.get("dry_run"):
        lines.append("  Dry run: trail.db not written.")
    return "\n".join(lines)


def _render_portability(res: Mapping[str, Any]) -> str:
    lines = [f"{f['path']}:{f['line']}: [{f['rule']}] {f['text']}" for f in res["findings"]]
    verdict = "PORTABLE" if res["clean"] else f"NOT PORTABLE: {len(res['findings'])} finding(s)"
    return "\n".join([*lines, f"{verdict} in {len(res['files'])} file(s)"])


def _render(res: Mapping[str, Any]) -> str:
    action = res.get("action")
    if action == "portability":
        return _render_portability(res)
    if action == "audit":
        return _render_audit(res)
    if action == "bloat":
        return _render_bloat(res)
    return _render_ab(res)


def run_eval_cli(args: Any) -> int:
    """Run `eval {ab|audit|bloat|portability}`, print the result, and return the process exit code."""
    as_json = bool(getattr(args, "json", False))
    try:
        res, code = _run(args)
    except (ValueError, OSError) as exc:
        if as_json:
            print(json.dumps({"ok": False, "action": args.action, "error": str(exc)}, indent=2))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1
    if as_json:
        print(json.dumps({"action": args.action, **res}, indent=2, default=str))
    else:
        print(_render({"action": args.action, **res}))
    return code
