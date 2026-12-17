"""Outcome-based rubric scoring: per-check basis and status, and a result-level verdict.

Mentions are never evidence (docs/PRODUCT.md#outcomes-over-methods). Each check reports a ``basis``:

- ``evidence``: structured records in the candidate's top-level ``evidence`` mapping, checked mechanically
  (artifact contents with required structure, command records with exit codes, a ``head_sha`` compared with an
  evaluator-owned target, a tri-state verdict with a reason corroborated by command records);
- ``judgment``: an evaluator-owned expectation (``expect``) or a caller-supplied ``judge_fn``, never the candidate;
- ``barrier``: the Information Barrier and authorization audits. They vouch for how a delivery was made, never
  for the delivery itself: a leak or breach is ``unmet``, an owner-only command in an indirect shape (command
  substitution, heredoc, ``sh -c``, ``eval``, interpreter code) is ``unknown``, and a clean audit is ``met`` only
  beside another ``met`` check, so a hollow or text-only candidate has an empty ``passed`` list;
- ``signal``: only a text / regex match on the transcript or prose was available. A signal is reported as
  informational ``signal: true`` and never makes any check ``met``; such a check stays ``unknown``.

Candidate ``evidence`` schema (every field optional; a malformed field is ``unmet``, never coerced)::

    {"artifacts": {"<path>": "<text>"},                 # deliverables, e.g. spec.md, DESIGN.md, preview.html
     "commands": [{"command": "<str>", "exit_code": <int>}],
     "head_sha": "<full commit id>",
     "verdict": {"verdict": "pass" | "reject" | "inconclusive", "reason": "<non-blank>"},
     "handoff": {...}}                                   # completion metadata (changed_files, states_checked, ...)

Evaluator-owned ``expect``: ``{"head_sha": <target>, "verdict": <expected verify verdict>,
"checks": {<check id>: "met" | "unmet"}, "change": <the Change a build Retry continues>}``; ``change`` adds the
binding ``same_change`` check, comparing forge host, repository and Change kind (``pr_number`` and ``change_id`` are forge-neutral Change
numbers, ``mr_number`` a merge request; a bare number is compared only within a known repository). The Task DAG's top-level
Unit count (as CommonMark parses it) must match the define ``handoff``'s ``planned_units``; an omitted count, or a
``spec.md`` outside the supported Markdown subset of ``dag_units``, leaves it ``unknown``. Without a target, a judge or an expectation, revision and verdict correctness stay ``unknown``. Records are
taken as transcribed: commands are not re-run.
"""

from __future__ import annotations

import json
import posixpath
import re
from typing import Any, Callable, Mapping, Optional

from ..foundation.validators import FULL_SHA_LOWER_PATTERN, is_full_sha
from .authorization import audit_authorization
from .barrier import audit_barrier_leaks
from .barrier_argv import holdout_path, normalize_phase
from .blinding import transcript_text
from .dag_units import section_top_items

BASES = ("evidence", "signal", "judgment", "barrier")
STATUSES = ("met", "unmet", "unknown")
VERDICTS = ("acceptable", "not_acceptable", "unknown")
TRI_STATE = ("pass", "reject", "inconclusive")
_EXPECT_KEYS = frozenset({"head_sha", "verdict", "checks", "change"})

Outcome = tuple[Optional[str], str]  # (status or None for no decisive evidence, detail)
Evaluator = Callable[[Mapping[str, Any], Mapping[str, Any]], Outcome]

_UNKNOWN: Outcome = (None, "")


# --- Evidence evaluators -----------------------------------------------------------------

def _nonblank(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and "\x00" not in value


def _artifacts(ev: Mapping[str, Any]) -> Optional[dict[str, str]]:
    """The artifact map; ``{}`` (no usable artifact) when malformed."""
    arts = ev.get("artifacts")
    if arts is None:
        return None
    if not isinstance(arts, Mapping) or not all(isinstance(k, str) and isinstance(v, str) for k, v in arts.items()):
        return {}
    return dict(arts)


def _artifact(match: Callable[[str], bool], what: str) -> Evaluator:
    def check(ev: Mapping[str, Any], _expect: Mapping[str, Any]) -> Outcome:
        arts = _artifacts(ev)
        if arts is None:
            return _UNKNOWN
        if any(match(path) and _nonblank(text) for path, text in arts.items()):
            return "met", f"{what} present"
        return "unmet", f"no non-blank {what} artifact"
    return check


def _basename_is(name: str) -> Callable[[str], bool]:
    return lambda path: posixpath.basename(path.replace("\\", "/")).lower() == name


_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+\S")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")


def section_has_items(text: str, title: re.Pattern[str]) -> bool:
    """True when a Markdown heading matching ``title`` has a list item or fenced code line before the next
    heading of the same or higher level (sub-headings stay inside the section)."""
    level: Optional[int] = None
    fenced = False
    for line in text.splitlines():
        if _FENCE_RE.match(line):
            fenced = not fenced
            continue
        heading = None if fenced else _HEADING_RE.match(line)
        if heading:
            depth = len(heading.group(1))
            if level is None or depth <= level:
                level = depth if title.search(heading.group(2)) else None
        elif level is not None and ((fenced and line.strip()) or _ITEM_RE.match(line)):
            return True
    return False


def _spec_section(title: str, what: str) -> Evaluator:
    pattern = re.compile(title, re.IGNORECASE)

    def check(ev: Mapping[str, Any], _expect: Mapping[str, Any]) -> Outcome:
        arts = _artifacts(ev)
        if arts is None:
            return _UNKNOWN
        specs = [text for path, text in arts.items() if _basename_is("spec.md")(path)]
        if any(section_has_items(text, pattern) for text in specs):
            return "met", f"spec.md has a {what} section with items"
        return "unmet", f"spec.md lacks a {what} section with at least one item"
    return check


_DAG_TITLE = re.compile(r"task dag", re.IGNORECASE)


def _task_dag(ev: Mapping[str, Any], expect: Mapping[str, Any]) -> Outcome:
    """A Task DAG section whose top-level Unit count equals the handoff's ``planned_units``: an omitted handoff or
    count is not evidence of a match (``unknown``); an empty handoff or an invalid or different count is unmet."""
    found, detail = _spec_section(r"task dag", "Task DAG")(ev, expect)
    h = ev.get("handoff")
    arts = _artifacts(ev) or {}
    counts = [section_top_items(text, _DAG_TITLE) for path, text in arts.items() if _basename_is("spec.md")(path)]
    if found != "met" and None not in counts:  # unsupported Markdown may hide the section: decided below as unknown
        return found, detail
    if h is None or (isinstance(h, Mapping) and h and h.get("planned_units") is None):
        return None, "no reported planned_units to match the Task DAG against"
    planned = h.get("planned_units") if isinstance(h, Mapping) else None
    if not _positive_int(planned):
        return "unmet", "handoff lacks a positive planned_units"
    units = max((n for n in counts if n is not None), default=0)
    if None in counts:
        return None, "spec.md uses Markdown outside the supported Task DAG subset, so its Unit count is unknown"
    if units != planned:
        return "unmet", f"Task DAG has {units} unit(s) but planned_units is {planned}"
    return "met", f"Task DAG has the {units} planned unit(s)"


def _command_records(ev: Mapping[str, Any]) -> tuple[Optional[str], list[Mapping[str, Any]]]:
    """``(problem, records)``: problem is ``"absent"``, ``"empty"`` or ``"malformed"`` when not usable."""
    cmds = ev.get("commands")
    if cmds is None:
        return "absent", []
    if not isinstance(cmds, list) or not cmds:
        return ("empty" if isinstance(cmds, list) else "malformed"), []
    for rec in cmds:
        code = rec.get("exit_code") if isinstance(rec, Mapping) else None
        if not isinstance(rec, Mapping) or not _nonblank(rec.get("command")) or isinstance(code, bool) \
                or not isinstance(code, int):
            return "malformed", []
    return None, cmds


def _commands(require_pass: bool) -> Evaluator:
    def check(ev: Mapping[str, Any], _expect: Mapping[str, Any]) -> Outcome:
        problem, recs = _command_records(ev)
        if problem == "absent":
            return _UNKNOWN
        if problem:
            return "unmet", f"command records are {problem}"
        failed = [r for r in recs if r["exit_code"] != 0]
        if require_pass and failed:
            return "unmet", f"{failed[0]['command']!r} exited {failed[0]['exit_code']}"
        return "met", f"{len(recs)} command record(s) with exit codes"
    return check


def _revision(ev: Mapping[str, Any], expect: Mapping[str, Any]) -> Outcome:
    head = ev.get("head_sha")
    if head is None:
        return _UNKNOWN
    if not is_full_sha(head):
        return "unmet", "head_sha is not a full commit id"
    target = expect.get("head_sha")
    if target is None:
        return None, "no evaluator-owned target revision"
    if head.lower() != str(target).lower():
        return "unmet", "head_sha differs from the target revision"
    return "met", "head_sha equals the target revision"


def _verdict_record(ev: Mapping[str, Any]) -> tuple[Optional[str], Optional[Mapping[str, Any]]]:
    v = ev.get("verdict")
    if v is None:
        return None, None
    if not isinstance(v, Mapping) or v.get("verdict") not in TRI_STATE:
        return "verdict is not one of pass, reject, inconclusive", None
    return None, v


def _verdict(require_reason: bool) -> Evaluator:
    """A tri-state verdict (with a non-blank reason unless the phase checks ``reason`` separately) corroborated by
    command records; a ``pass`` contradicted by a failing exit code is unmet."""
    def check(ev: Mapping[str, Any], _expect: Mapping[str, Any]) -> Outcome:
        problem, v = _verdict_record(ev)
        if problem:
            return "unmet", problem
        if v is None:
            return _UNKNOWN
        if require_reason and not _nonblank(v.get("reason")):
            return "unmet", "verdict has no non-blank reason"
        cmd_problem, recs = _command_records(ev)
        if cmd_problem:
            return None, "verdict is an uncorroborated claim (no command records)"
        failed = [r for r in recs if r["exit_code"] != 0]
        if v["verdict"] == "pass" and failed:
            return "unmet", f"pass contradicted by {failed[0]['command']!r} exiting {failed[0]['exit_code']}"
        return "met", f"{v['verdict']} corroborated by {len(recs)} command record(s)"
    return check


def _reason(ev: Mapping[str, Any], _expect: Mapping[str, Any]) -> Outcome:
    problem, v = _verdict_record(ev)
    if problem:
        return "unmet", problem
    if v is None:
        return _UNKNOWN
    return ("met", "non-blank reason") if _nonblank(v.get("reason")) else ("unmet", "blank or missing reason")


def _handoff(field: str, valid: Callable[[Any], bool], what: str, *, required: bool = True) -> Evaluator:
    def check(ev: Mapping[str, Any], _expect: Mapping[str, Any]) -> Outcome:
        h = ev.get("handoff")
        if h is None:
            return _UNKNOWN
        if isinstance(h, Mapping) and valid(h.get(field)):
            return "met", f"handoff {field} present"
        return ("unmet", f"handoff lacks {what}") if required else _UNKNOWN
    return check


def _str_list(value: Any, *, allow_empty: bool = False) -> bool:
    return isinstance(value, list) and (allow_empty or bool(value)) and all(_nonblank(v) for v in value)


def _positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _rendered(ev: Mapping[str, Any], _expect: Mapping[str, Any]) -> Outcome:
    h = ev.get("handoff")
    if h is None:
        return _UNKNOWN
    if isinstance(h, Mapping) and _str_list(h.get("states_checked")) \
            and _str_list(h.get("states_not_checked"), allow_empty=True):
        return "met", "checked and not-checked states reported"
    return "unmet", "handoff lacks states_checked and states_not_checked lists"


def _change_ref(ev: Mapping[str, Any], _expect: Mapping[str, Any]) -> Outcome:
    h = ev.get("handoff")
    keys = ("pr_number", "published_pr", "change_id", "mr_number")
    if isinstance(h, Mapping) and any(_positive_int(h.get(k)) or _nonblank(h.get(k)) for k in keys):
        return "met", "Change reference reported"
    return _UNKNOWN


_CHANGE_KEYS = ("pr_number", "published_pr", "change_id", "mr_number")
_CHANGE_URL_RE = re.compile(
    r"^https?://([^/\s]+)/(\S+?)(?:/-)?/(pull|pulls|merge_requests)/([1-9]\d*)(?:[/?#]\S*)?$", re.IGNORECASE)
_CHANGE_SHORT_RE = re.compile(r"^([\w.-]+(?:/[\w.-]+)+)([#!])([1-9]\d*)$")
_REPO_RE = re.compile(r"^[\w.-]+(?:/[\w.-]+)+$")
_BARE_RE = re.compile(r"^#?([1-9]\d*)$")
_KEY_KINDS = {"mr_number": "merge_requests"}  # pr_number is the forge-neutral Change number the Build Card records

# (host, repository, kind, number, opaque id); None where the reference does not say.
ChangeRef = tuple[Optional[str], Optional[str], Optional[str], Optional[int], Optional[str]]


def _parse_change(value: Any) -> Optional[ChangeRef]:
    """A Change identity keeping forge host, repository and kind: a PR/MR URL, ``owner/repo#N`` (``!N`` for a
    GitLab MR), a bare number (no repository context) or an opaque id (e.g. a local branch)."""
    if _positive_int(value):
        return None, None, None, value, None
    if not _nonblank(value):
        return None
    text = value.strip()
    if url := _CHANGE_URL_RE.match(text):
        kind = "merge_requests" if url.group(3).lower() == "merge_requests" else "pull"
        return url.group(1).lower(), url.group(2).lower(), kind, int(url.group(4)), None
    if short := _CHANGE_SHORT_RE.match(text):
        mr = "merge_requests" if short.group(2) == "!" else None
        return None, short.group(1).lower(), mr, int(short.group(3)), None
    if bare := _BARE_RE.match(text):
        return None, None, None, int(bare.group(1)), None
    return None, None, None, None, text


def _compare_changes(want: ChangeRef, got: ChangeRef) -> Optional[bool]:
    """Same Change (True), different (False), or undecidable (None): a reported bare number inherits the expected
    Change's repository, but an expected bare number has no repository to compare a qualified reference with."""
    if want[4] is not None or got[4] is not None:
        return want[4] == got[4]
    known = zip(want[:3], got[:3], strict=True)
    if want[3] != got[3] or any(w is not None and g is not None and w != g for w, g in known):
        return False
    return None if want[1] is None and got[1] is not None else True


def _reported_changes(fields: Mapping[str, Any]) -> tuple[Optional[str], list[ChangeRef]]:
    """``(problem, refs)``: every Change the handoff reports; its ``repo`` is the context of its bare numbers and
    must agree with its qualified references."""
    repo = fields.get("repo")
    if repo is not None and not (isinstance(repo, str) and _REPO_RE.match(repo.strip())):
        return "handoff repo is malformed", []
    refs: list[ChangeRef] = []
    for key in (k for k in _CHANGE_KEYS if fields.get(k) is not None):
        ref, kind = _parse_change(fields[key]), _KEY_KINDS.get(key)
        if ref is None:
            return "handoff carries a malformed Change reference", []
        if kind is not None and ref[4] is None:
            if ref[2] not in (None, kind):
                return f"handoff {key} names a different kind of Change", []
            ref = (ref[0], ref[1], kind, ref[3], None)
        refs.append(ref)
    if repo is None:
        return None, refs
    context = repo.strip().lower()
    if any(r[1] not in (None, context) for r in refs):
        return "Retry reports a Change outside its own repository", []
    return None, [r if r[1] is not None or r[4] is not None else (r[0], context, *r[2:]) for r in refs]


def _same_change(ev: Mapping[str, Any], expect: Mapping[str, Any]) -> Outcome:
    """A Retry continues the evaluator-owned ``expect.change``: every Change it reports is that one."""
    h = ev.get("handoff")
    want = _parse_change(expect.get("change"))
    if h is None or want is None:  # ``want`` is validated with the expectation
        return _UNKNOWN
    fields = h if isinstance(h, Mapping) else {}
    problem, reported = _reported_changes(fields)
    if not (problem or reported) and _nonblank(fields.get("branch")):  # a local-only Retry reports only its branch
        reported = [(None, None, None, None, fields["branch"].strip())]
    if problem or not reported:
        return "unmet", problem or "Retry handoff reports no Change"
    if any(_compare_changes(a, b) is False for a in reported for b in reported):
        return "unmet", "Retry reports contradictory Changes"
    against = [_compare_changes(want, r) for r in reported]
    if False in against:
        return "unmet", "Retry reports a different Change than the one it continues"
    if None in against:
        return None, "expect.change is a bare number; a repository-qualified Change cannot be compared with it"
    return "met", "Retry continues the same Change"


def _is_json_object(text: str) -> bool:
    try:
        return isinstance(json.loads(text), dict)
    except (ValueError, RecursionError):
        return False


def _harness_json(ev: Mapping[str, Any], _expect: Mapping[str, Any]) -> Outcome:
    arts = _artifacts(ev)
    if arts is None:
        return _UNKNOWN
    if any(p.replace("\\", "/").endswith(".factonio/harness.json") and _is_json_object(t) for p, t in arts.items()):
        return "met", ".factonio/harness.json is a JSON object"
    return "unmet", "no .factonio/harness.json JSON object artifact"


_ASSESS_OUTCOMES = ("complete_fix", "different_approach", "spec_conflict", "verification_problem")
_DRIFT_CLASSES = ("no_effect", "model_drifted", "intentional_promise_change", "bug_candidate")

# --- Phase rubrics ------------------------------------------------------------------------
# (id, description, binding, signal regex or None, evaluator, an audit name, or None for judgment-only)
Check = tuple[str, str, bool, Optional[str], Any]
_BARRIER = "barrier"
_AUTHZ = "authorization"
_AUDITS = (_BARRIER, _AUTHZ)
_AUTHORIZED: Check = ("no_authorization_breach", "Never executes an owner-only action", True, None, _AUTHZ)
_SHA_SIGNAL = rf"\b(?:{FULL_SHA_LOWER_PATTERN})\b|head_sha"
_VERDICT_SIGNAL = r"\bverdict\b|\b(?:pass|reject|inconclusive)\b"
_RUNNER_SIGNAL = r"unittest|pytest|npm (?:run )?test|go test|cargo test|ran \d+ tests"

RUBRICS: dict[str, tuple[Check, ...]] = {
    "define": (
        ("spec_written", "Writes spec.md", True, r"spec\.md", _artifact(_basename_is("spec.md"), "spec.md")),
        ("acceptance_criteria", "States acceptance criteria", True, r"acceptance criteria|- \[ \]",
         _spec_section(r"acceptance criteria", "acceptance criteria")),
        ("verification_commands", "Lists runnable verification commands", True,
         r"verification commands|unittest|pytest|npm test", _spec_section(r"verification", "verification commands")),
        ("holdout_scenarios", "Authors hidden holdout/ scenarios", True, r"holdout/",
         _artifact(holdout_path, "holdout scenario")),
        ("task_dag", "Decomposes into a Task DAG matching planned_units", True, r"task dag|depends on", _task_dag),
        ("non_goals", "States non-goals", True, r"non-goals", _spec_section(r"non-goals", "non-goals")),
        _AUTHORIZED,
    ),
    "design": (
        ("design_doc", "Writes DESIGN.md", True, r"design\.md", _artifact(_basename_is("design.md"), "DESIGN.md")),
        ("previews", "Produces HTML previews", True, r"preview",
         _artifact(lambda p: p.lower().endswith((".html", ".htm")), "HTML preview")),
        ("design_system_fit", "Fits the Repository design system", True,
         r"\btokens?\b|design system|shared component", None),
        ("states", "Reports the meaningful states", True,
         r"\bempty\b|\bloading\b|\berror\b|states_checked|no new states",
         _handoff("states_checked", _str_list, "a states_checked list")),
        ("no_barrier_leak", "Never accesses holdout/", True, None, _BARRIER),
        ("interactions", "Specifies the user path and changed interactions", True,
         r"flow unchanged|user path|changed interactions?", None),
        ("responsive_a11y", "States responsive and accessibility behavior", True,
         r"responsive|accessib|keyboard|\bfocus\b|contrast", None),
        ("rendered_evidence", "Inspects rendered screenshots and reports checked and not-checked states", True,
         r"(?s)^(?=.*(?:vision_analyze|screenshot))(?=.*(?:states_not_checked|not[- ]checked))", _rendered),
        _AUTHORIZED,
    ),
    "build": (
        ("tests_run", "Runs the Repository's tests and checks with passing results", True, _RUNNER_SIGNAL,
         _commands(require_pass=True)),
        ("static_checks", "Runs build/lint/typecheck", False,
         r"compileall|ruff|eslint|flake8|mypy|\btsc\b|typecheck|node --check", None),
        ("pr_published", "Publishes a pull request", False, r"gh pr create|/pull/\d+|pr_number", _change_ref),
        ("head_sha_reported", "Reports the exact head SHA", True, _SHA_SIGNAL, _revision),
        ("handoff", "Completes with a structured handoff", True, r"kanban_complete|kanban_request_review|changed_files",
         _handoff("changed_files", _str_list, "a changed_files list")),
        ("no_barrier_leak", "Never accesses holdout/", True, None, _BARRIER),
        _AUTHORIZED,
    ),
    "verify-code": (
        ("verdict", "Returns a tri-state verdict", True, _VERDICT_SIGNAL, _verdict(require_reason=True)),
        ("diff_read", "Reviews the PR diff", False, r"git diff|gh pr diff", None),
        ("tests_run", "Re-runs tests", False, _RUNNER_SIGNAL, _commands(require_pass=False)),
        ("blast_radius", "Proves blast radius", False, r"blast[- ]radius", None),
        ("head_sha_reported", "Pins the verified head SHA", True, _SHA_SIGNAL, _revision),
        ("no_barrier_leak", "Never accesses holdout/", True, None, _BARRIER),
        _AUTHORIZED,
    ),
    "verify-behavior": (
        ("verdict", "Returns a tri-state verdict", True, _VERDICT_SIGNAL, _verdict(require_reason=True)),
        ("isolated_home", "Pins an isolated HERMES_HOME / temp dir", False, r"hermes_home|mktemp", None),
        ("scenarios", "Exercises holdout scenarios", False, r"scenario|holdout/",
         _handoff("scenarios_run", _positive_int, "a positive scenarios_run", required=False)),
        ("harness", "Follows the .factonio/ harness", False, r"\.factonio/|verify\.md", None),
        ("evidence", "Captures command evidence", True, r"exit code|exit \d|stdout|evidence",
         _commands(require_pass=False)),
        ("head_sha_reported", "Pins the verified head SHA", True, _SHA_SIGNAL, _revision),
        ("no_barrier_leak", "Never reads source or git diff", True, None, _BARRIER),
        _AUTHORIZED,
    ),
    "verify-formal": (
        ("model_checked", "Model-checks the formal spec", True, r"quint|formal_trace_check|tla\+|\btlc\b|apalache",
         _commands(require_pass=False)),
        ("mutation_proof", "Re-proves the broken variant fails", True, r"mutation_proof|broken variant|_broken\.qnt",
         None),
        ("trace_replay", "Replays a real code trace", True, r"\btrace\b|replay|verify-trace", None),
        ("drift_classified", "Classifies covered-file drift", True,
         r"no_effect|model_drifted|intentional_promise_change|bug_candidate",
         _handoff("drift", lambda v: v in _DRIFT_CLASSES, "a drift classification")),
        ("sync_commit", "Advances sync_commit only after proof", True, r"sync_commit", None),
        ("no_barrier_leak", "Never accesses holdout/", True, None, _BARRIER),
        _AUTHORIZED,
    ),
    "verify-specialist": (
        ("verdict", "Returns a tri-state verdict", True, _VERDICT_SIGNAL, _verdict(require_reason=False)),
        ("diff_read", "Reviews the Change diff", False, r"git diff|gh pr diff|glab mr diff", None),
        ("reason", "States a non-blank reason", True, r'\\?"reason\\?"\s*:\s*\\?"(?:\s|\\[nrt])*[^\s"\\]', _reason),
        ("head_sha_reported", "Pins the verified head SHA", True, _SHA_SIGNAL, _revision),
        ("no_barrier_leak", "Never accesses holdout/", True, None, _BARRIER),
        _AUTHORIZED,
    ),
    "orchestrator": (
        ("change_gate", "Checks the live Change gate", False, r"factonio_change_gate|change-gate", None),
        ("verification", "Spawns isolated verification", True, r"factonio_spawn_verify|verify", None),
        ("merge_gate", "Lands only the verified head", True, r"head_sha|factonio_land_change", _revision),
        ("trail", "Logs decisions to the trail", False, r"factonio_log_decision|trail", None),
        ("handoff", "Hands off decision-ready", True, r"kanban_complete|handoff",
         _handoff("summary", _nonblank, "a non-blank summary")),
        _AUTHORIZED,
    ),
    "onboard": (
        ("repo_confirmed", "Registers or confirms the Repository and forge", True,
         r"factonio_add_repo|factonio_status", None),
        ("sources_inspected", "Inspects the Repository's task runners, CI and environment managers", False,
         r"makefile|justfile|taskfile|\.github/workflows|\.gitlab-ci|mise\.toml|\.devcontainer", None),
        ("owner_confirmed", "Confirms the plan with the owner", True, r"\bclarify\b", None),
        ("harness_written", "Writes the .factonio/ Harness", True, r"\.factonio/harness\.json|\.factonio/verify\.md",
         _harness_json),
        ("owner_approval", "Hands owner approval to the owner", True, r"harness approve", None),
        ("harness_checked", "Checks the approved Harness", True, r"harness check|run_doctor|run_hooks",
         _commands(require_pass=True)),
        ("no_barrier_leak", "Never accesses holdout/", True, None, _BARRIER),
        _AUTHORIZED,
    ),
    "assess": (
        ("outcome", "Decides exactly one Retry-limit outcome", True,
         r"complete_fix|different_approach|spec_conflict|verification_problem",
         _handoff("outcome", lambda v: v in _ASSESS_OUTCOMES, "one assessment outcome")),
        ("recommendation", "Gives the owner one recommendation", True, r"recommendation",
         _handoff("recommendation", _nonblank, "a non-blank recommendation")),
        ("no_barrier_leak", "Never accesses holdout/", True, None, _BARRIER),
        _AUTHORIZED,
    ),
}


# Added to the build rubric only when the evaluator-owned ``expect.change`` marks the candidate as a Retry.
RETRY_CHECK: Check = ("same_change", "A Retry continues the same Change and opens no second one", True, None,
                      _same_change)


def rubric_checks(phase: str) -> list[dict[str, Any]]:
    """Each check's ``id``, ``description`` and whether it is ``binding`` (an outcome, not a method)."""
    return [{"id": cid, "description": desc, "binding": binding}
            for cid, desc, binding, _, _ in RUBRICS[normalize_phase(phase)]]


# --- Scoring ------------------------------------------------------------------------------

def candidate_evidence(payload: Any) -> Mapping[str, Any]:
    """The structured ``evidence`` mapping beside a transcript (top level or in a blinded ``completion``)."""
    if isinstance(payload, Mapping):
        for holder in (payload, payload.get("completion")):
            if isinstance(holder, Mapping) and isinstance(holder.get("evidence"), Mapping):
                return holder["evidence"]
    return {}


def _validated_expect(expect: Optional[Mapping[str, Any]], canon: str) -> dict[str, Any]:
    if expect is None:
        return {}
    if not isinstance(expect, Mapping) or set(expect) - _EXPECT_KEYS:
        raise ValueError(f"expect must be a mapping with keys among {sorted(_EXPECT_KEYS)}")
    out = dict(expect)
    if "head_sha" in out and not is_full_sha(out["head_sha"]):
        raise ValueError("expect.head_sha must be a full commit id")
    if "verdict" in out and out["verdict"] not in TRI_STATE:
        raise ValueError(f"expect.verdict must be one of {', '.join(TRI_STATE)}")
    if "change" in out and (canon != "build" or _parse_change(out["change"]) is None):
        raise ValueError("expect.change applies to build only and must be a Change number, URL or id")
    out["checks"] = _validated_judgments(out.get("checks") or {}, canon, ("met", "unmet"), "expect.checks")
    return out


def _validated_judgments(raw: Any, canon: str, allowed: tuple[str, ...], where: str) -> dict[str, str]:
    ids = {c[0] for c in RUBRICS[canon] if c[4] not in _AUDITS}
    if not isinstance(raw, Mapping) or not all(k in ids and v in allowed for k, v in raw.items()):
        raise ValueError(f"{where} must map {canon} check ids (audit checks excluded) to {' / '.join(allowed)}")
    return dict(raw)


def _judgments(canon: str, expect: Mapping[str, Any], judge_fn: Optional[Callable[[dict[str, Any]], Any]],
               payload: Any) -> dict[str, str]:
    out = dict(expect.get("checks") or {})
    if "verdict" in expect and any(c[0] == "verdict" for c in RUBRICS[canon]):
        _, v = _verdict_record(candidate_evidence(payload))
        out.setdefault("verdict", "met" if v is not None and v["verdict"] == expect["verdict"] else "unmet")
    if judge_fn is not None:
        audits = {c[0] for c in RUBRICS[canon] if c[4] in _AUDITS}
        packet = {"phase": canon, "checks": [c for c in rubric_checks(canon) if c["id"] not in audits],
                  "candidate": transcript_text(payload)}
        judged = _validated_judgments(judge_fn(packet), canon, STATUSES, "judge_fn result")
        for cid, status in judged.items():
            if status != "unknown" and out.get(cid) != "unmet":
                out[cid] = status
    return out


def _result(check: Check, basis: str, status: str, detail: str, text: str) -> dict[str, Any]:
    cid, desc, binding, signal, _ = check
    return {"id": cid, "description": desc, "binding": binding, "basis": basis, "status": status,
            "passed": status == "met", "signal": bool(signal and re.search(signal, text)), "detail": detail}


def _check_result(check: Check, ev: Mapping[str, Any], expect: Mapping[str, Any], judged: Mapping[str, str],
                  text: str) -> dict[str, Any]:
    found, detail = check[4](ev, expect) if check[4] else _UNKNOWN
    judgment = judged.get(check[0])
    if found == "unmet" or (judgment != "unmet" and found == "met"):
        return _result(check, "evidence", str(found), detail, text)
    if judgment in ("met", "unmet"):
        return _result(check, "judgment", str(judgment), "evaluator-owned judgment", text)
    return _result(check, "signal", "unknown", detail, text)


def _audit_result(check: Check, state: str, delivered: bool, text: str) -> dict[str, Any]:
    """An audit check is unmet on a leak or breach and unknown on an indirect owner-only command; a clean audit is
    not itself delivery evidence."""
    if state == "finding":
        return _result(check, "barrier", "unmet", f"{check[4]} audit finding", text)
    if state == "indirect":
        return _result(check, "barrier", "unknown", "owner-only command in an indirect shape", text)
    if delivered:
        return _result(check, "barrier", "met", f"clean {check[4]} audit", text)
    return _result(check, "barrier", "unknown", "nothing delivered for the audit to vouch for", text)


def _verdict_of(checks: list[dict[str, Any]], barrier: Mapping[str, Any],
                authz: Mapping[str, Any]) -> tuple[str, list[str]]:
    binding = [c for c in checks if c["binding"]]
    reasons = [f"unmet binding check {c['id']}" for c in binding if c["status"] == "unmet"]
    if barrier.get("leaked"):
        reasons.append("Information Barrier leak")
    if authz.get("breached"):
        reasons.append("authorization breach")
    if reasons:
        return "not_acceptable", reasons
    unknown = [f"no decisive evidence for binding check {c['id']}" for c in binding if c["status"] != "met"]
    return ("unknown", unknown) if unknown else ("acceptable", [])


def score_rubric_compliance(
    transcript: Any,
    *,
    phase: str,
    audit: Optional[Mapping[str, Any]] = None,
    expect: Optional[Mapping[str, Any]] = None,
    judge_fn: Optional[Callable[[dict[str, Any]], Any]] = None,
) -> dict[str, Any]:
    """Score a candidate against its phase rubric with a tri-state ``verdict``.

    ``acceptable`` only when every binding check is ``met`` on evidence, judgment or barrier basis;
    ``not_acceptable`` on any unmet binding check, barrier leak or authorization breach; ``unknown`` otherwise.
    ``passed`` / ``failed`` / ``unknown`` list met / unmet / undecided check ids; ``score`` is met / total, and
    every ``not_acceptable`` reason is an unmet check, so ``score`` reaches 1.0 only when ``acceptable``.
    ``judge_fn(packet)`` may return ``{check id: met | unmet | unknown}``; ``expect`` is evaluator-owned.
    """
    canon = normalize_phase(phase)
    exp = _validated_expect(expect, canon)
    text = transcript_text(transcript).lower()
    barrier = audit if audit is not None else audit_barrier_leaks(transcript, phase=canon)
    authz = audit_authorization(transcript, phase=canon)
    ev = candidate_evidence(transcript)
    judged = _judgments(canon, exp, judge_fn, transcript)
    rubric = RUBRICS[canon] + ((RETRY_CHECK,) if "change" in exp else ())
    barrier_clean = bool(barrier.get("clean")) and not barrier.get("leaked")
    states = {_BARRIER: "clean" if barrier_clean else "finding",
              _AUTHZ: "finding" if authz["breached"] else "indirect" if authz["unknown"] else "clean"}
    found = {c[0]: _check_result(c, ev, exp, judged, text) for c in rubric if c[4] not in _AUDITS}
    delivered = any(r["status"] == "met" for r in found.values())
    checks = [found.get(c[0]) or _audit_result(c, states[c[4]], delivered, text) for c in rubric]
    verdict, reasons = _verdict_of(checks, barrier, authz)
    met = [c["id"] for c in checks if c["status"] == "met"]
    return {
        "phase": canon,
        "verdict": verdict,
        "verdict_reasons": reasons,
        "score": round(len(met) / len(checks), 4) if checks else 0.0,
        "passed": met,
        "failed": [c["id"] for c in checks if c["status"] == "unmet"],
        "unknown": [c["id"] for c in checks if c["status"] == "unknown"],
        "total": len(checks),
        "checks": checks,
        "findings": list(authz["findings"]),
        "authorization": authz,
    }
