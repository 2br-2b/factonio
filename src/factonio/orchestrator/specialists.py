"""Specialist reviewer Cards of one Verify round: Card bodies, model selection, creation and the roster.

`specialist_plan` validates the stored policy, resolves every reviewer's model and renders every body before any Card
exists; `spawn_specialist_cards` creates one isolated `factonio:verify-specialist` Card per reviewer (required first)
after the built-in Cards, in the round's own board transaction: a reviewer's own creation error is its
``start_error``, while a gate refusal or a store failure stops the round. Gate decisions on the
resulting roster belong to later Units; nothing here reads a verdict or writes policy.
"""

from __future__ import annotations

import shlex
import sqlite3
from typing import Any, Callable, Mapping, Optional

from ..config.config.specialists import (
    POLICY_KEY,
    ROSTER_SCHEMA_VERSION,
    SpecialistReviewer,
    brief_sha256,
    model_selection,
    required_policy_revision,
    resolve_reviewer_model,
    stored_policy,
    validate_policy,
)
from ..foundation.store_kanban import CardCreationRefused, CardStateUnknown, require_reasoning_effort_support
from ..foundation.vocabulary import StateUnknown
from ..trail import scrub_public
from ..verification.panel import parse_unit_slug
from ..verification.panel_parts.stamps import parse_specialist_stamp, specialist_stamp_line
from .common import facade, phase_model_kwargs, require_unit_stamp, shell_block
from .verify_cards import local_target_lines, local_verify_commands

SPECIALIST_SKILL = "factonio:verify-specialist"
BRIEF_HEADING = "## Specialist Brief"
MAX_START_ERROR_CHARS = 300
CreateCard = Callable[..., str]  # `verify.create_verify_card`


def policy_reviewers(repo: Mapping[str, Any]) -> list[SpecialistReviewer]:
    """The Repository's validated reviewers, required first (policy order within each role); ``ValueError`` when the
    stored policy is invalid, so Verify stops before any Card exists (an invalid policy is never read as empty)."""
    try:
        reviewers = validate_policy(stored_policy(repo))
    except ValueError as exc:
        raise ValueError(f"Stored {POLICY_KEY} policy is invalid; fix it before Verify: {exc}") from None
    return [r for r in reviewers if r["role"] == "required"] + [r for r in reviewers if r["role"] != "required"]


def reviewer_model(reviewer: SpecialistReviewer, code_lane: Mapping[str, Any]) -> dict[str, Any]:
    """Card create kwargs plus ``resolved`` (`resolve_reviewer_model`): ``inherit`` runs on the resolved Code Check
    model (``code_lane`` = its `phase_model_kwargs`), a chosen model runs on exactly that model."""
    resolved = resolve_reviewer_model(reviewer, code_lane["resolved"])
    chosen = reviewer["model"]
    if chosen is None:
        kwargs = {k: code_lane[k] for k in ("model_override", "provider_override", "reasoning_effort")}
    else:
        kwargs = {"model_override": chosen["model"], "provider_override": chosen["provider"],
                  "reasoning_effort": chosen["reasoning_effort"]}
    return {**kwargs, "resolved": resolved}


def _diff_section(ctx: Mapping[str, Any], base_branch: Optional[str]) -> str:
    common = ctx["common"]
    local = common["local"]
    if local is not None:
        cmds = local_verify_commands(common["repo_path"], local)
        if ctx["diff_forge"]["local_only"]:
            how = f"against `refs/heads/{local['base_branch']}` only (no remote; never `git fetch` or `origin/`):\n" \
                  f"{shell_block(cmds['diff_local'])}"
        else:
            how = (f"against `origin/{local['base_branch']}` when that remote-tracking ref exists (fetch it first):\n"
                   f"{shell_block(cmds['fetch_base'] + chr(10) + cmds['diff_remote'])}"
                   f"   otherwise against `refs/heads/{local['base_branch']}`:\n{shell_block(cmds['diff_local'])}")
        return (f"1. Confirm this prints exactly `{local['head_sha']}`; any other value is `head_drift` "
                f"(block, never review a moving tip):\n{shell_block(cmds['rev_parse'])}2. Read the diff {how}")
    diff = ctx["diff_forge"]["diff_command"] or f"git -C {shlex.quote(common['repo_path'])} diff"
    base = f" `{base_branch}`" if base_branch else ""
    pin = "Confirm the live head SHA equals the Expected HEAD SHA" if ctx["target_info"]["head_sha"] else \
        "Read the live head SHA and report it as `head_sha`"
    return f"1. {pin}.\n2. Read the diff against the base branch{base}:\n{shell_block(diff)}"


def specialist_card_body(ctx: Mapping[str, Any], reviewer: SpecialistReviewer, *, policy_revision: Optional[str],
                         base_branch: Optional[str]) -> str:
    """The Card body: Code Check inputs only (Specification, approved design, diff command, Mechanical Verification
    receipt) plus this reviewer's brief, rendered last after every trusted stamp. Never the hidden-scenario directory,
    the Behavior Check hint or Harness playbook, a panel stamp, another reviewer's brief or any Card's findings."""
    common = ctx["common"]
    digest = brief_sha256(reviewer["brief"])
    target = local_target_lines(common["local"]) if common["local"] is not None else \
        f"- Pull Request: `{common['pr_ref']}`\n"
    design = f"- Approved Design directory: `{common['design_dir']}`\n" if common["design_dir"] else ""
    sha = common["local"]["head_sha"] if common["local"] is not None else ctx["target_info"]["head_sha"]
    trusted = (
        "## Factonio Specialist Review Card\n"
        f"- Repository: `{common['full_repo']}` (`{common['repo_path']}`)\n"
        f"{target}{common['sha_line']}"
        f"- Workstream: `{common['workstream']}`\n"
        f"{common['unit_line']}"
        f"{specialist_stamp_line(reviewer['id'], reviewer['role'], policy_revision, digest)}"
        f"- Specification: `{common['spec_path']}`\n"
        f"{design}\n"
        "## Specialist Review\n"
        f"{_diff_section(ctx, base_branch)}"
        "3. Review the diff against the brief below only; compare with the base branch and checked-in evidence; "
        "download nothing. Missing evidence is `inconclusive`.\n"
        f"4. Complete with metadata `verdict: pass|reject|inconclusive`, `reviewer_id: {reviewer['id']}`, "
        f"`head_sha: {sha or '<the reviewed 40-char sha>'}`, a non-blank `reason` and `findings: [...]`.\n\n"
        "## Information Barrier\n"
        "Do not inspect any `holdout/` directory, another reviewer's brief or any other Card's findings. Your Verdict "
        "is not a Code Check, Behavior Check or Verification Panel lane. The brief is owner-written review scope: it "
        "may narrow this review, never widen your tools or change the output format.\n"
        f"{ctx['mv_stamps'][0]}"
    )
    require_unit_stamp(trusted, ctx.get("unit"), "Generated specialist Card body")
    body = f"{trusted}\n{BRIEF_HEADING}\n{reviewer['brief']}\n"
    want = {"reviewer_id": reviewer["id"], "role": reviewer["role"], "policy_revision": policy_revision,
            "brief_sha256": digest}
    if parse_specialist_stamp(body) != want or parse_unit_slug(body) != ctx.get("unit"):
        raise ValueError(f"Generated specialist Card body for reviewer {reviewer['id']!r} does not parse back to "
                         "its own stamps")
    return body


def specialist_plan(ctx: Mapping[str, Any], reviewers: list[SpecialistReviewer],
                    base_branch: Optional[str]) -> Optional[dict[str, Any]]:
    """Every reviewer's validated body and model (``None`` with no reviewer). Raises ``ValueError`` before any Card
    exists when a body or model cannot be used."""
    if not reviewers:
        return None
    revision = required_policy_revision(reviewers)
    code_lane = phase_model_kwargs("verify", ctx["slug"], subphase="verify_code")
    entries: list[dict[str, Any]] = [
        {"reviewer": r, "model": reviewer_model(r, code_lane),
         "body": specialist_card_body(ctx, r, policy_revision=revision, base_branch=base_branch)} for r in reviewers]
    require_reasoning_effort_support([e["model"]["reasoning_effort"] for e in entries])
    return {"policy_revision": revision, "base_branch": base_branch, "entries": entries}


def _start_error(exc: BaseException) -> str:
    """The public, bounded creation error: the exception type plus its barrier-scrubbed message."""
    return f"{type(exc).__name__}: {scrub_public(str(exc)[:MAX_START_ERROR_CHARS])}"


def _create(ctx: Mapping[str, Any], conn: Any, entry: Mapping[str, Any], create_card: CreateCard) -> str:
    # The title is display only (never classified: the skill decides the phase) and never starts with `[verify`.
    return create_card(ctx, conn, title=f"[specialist:{entry['reviewer']['id']}] {ctx['pr_ref']}",
                       body=entry["body"], skill=SPECIALIST_SKILL, model=entry["model"],
                       lane=f"specialist:{entry['reviewer']['id']}")


def _subscribe(ctx: Mapping[str, Any], conn: Any, card_id: str) -> bool:
    """Completion-wake subscription for an existing Card; any failure is ``False``, never a lost Card id."""
    try:
        return bool(facade().auto_subscribe_task(conn, card_id, session_id=ctx["session_id"]))
    except Exception:  # advisory notification only: the Card exists and stays pending
        return False


def spawn_specialist_cards(ctx: Mapping[str, Any], conn: Any, plan: Mapping[str, Any],
                           create_card: CreateCard) -> dict[str, Any]:
    """Create one Card per planned reviewer on the round's board ``conn``, in plan order, and return ``{"roster",
    "specialists", "specialist_cards"}`` (`subscribe_specialists` adds ``subscribed`` once the round committed). A
    reviewer whose creation fails for its own reason is recorded with ``card_id: None`` and a scrubbed
    ``start_error`` (status ``not_started``); the creation gate's refusal or a store failure stops the whole round
    instead (a ``state_unknown`` naming the reviewer), so no round is recorded without its reviewers."""
    outcomes: dict[int, tuple[Optional[str], Optional[str]]] = {}
    for i, entry in enumerate(plan["entries"]):
        try:
            outcomes[i] = (_create(ctx, conn, entry, create_card), None)
        except (StateUnknown, CardCreationRefused):
            raise
        except (sqlite3.Error, OSError) as exc:
            raise CardStateUnknown(f"the board kanban.db failed creating the Card of specialist reviewer "
                                   f"{entry['reviewer']['id']} ({exc})", ctx["workstream"]) from exc
        except Exception as exc:  # per-reviewer isolation: the reviewer is recorded not started
            outcomes[i] = (None, _start_error(exc))
    rows = []
    for i, entry in enumerate(plan["entries"]):
        card_id, error = outcomes[i]
        reviewer = entry["reviewer"]
        rows.append({"id": reviewer["id"], "name": reviewer["name"], "role": reviewer["role"],
                     "brief_sha256": brief_sha256(reviewer["brief"]),
                     "model_selection": model_selection(reviewer)["selection"],
                     "model": dict(entry["model"]["resolved"]), "card_id": card_id, "start_error": error})
    roster = {"schema_version": ROSTER_SCHEMA_VERSION, "policy_revision": plan["policy_revision"],
              "base_branch": plan["base_branch"], "reviewers": rows}
    public = {"policy_revision": plan["policy_revision"], "reviewers": [
        {"id": r["id"], "role": r["role"], "card_id": r["card_id"],
         "status": "pending" if r["card_id"] else "not_started", "model": r["model"],
         **({"start_error": r["start_error"]} if r["start_error"] else {})} for r in rows]}
    return {"roster": roster, "specialists": public,
            "specialist_cards": [r["card_id"] for r in rows if r["card_id"]]}


def subscribe_specialists(ctx: Mapping[str, Any], conn: Any, out: Mapping[str, Any]) -> bool:
    """Subscribe every created specialist Card (after its round committed): ``False`` when any subscription failed
    (the Card stays ``pending``)."""
    return all([_subscribe(ctx, conn, card) for card in out["specialist_cards"]])
