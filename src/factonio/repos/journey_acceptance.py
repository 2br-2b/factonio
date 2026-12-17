"""Owner-only acceptance of one Change's journey-contract loosening (``journey_contract_acceptance`` rows).

Thin shell over the pure core (`harness.journey_acceptance`): it resolves the base and head commits and their committed
Harnesses strictly read-only (``git rev-parse`` / ``git show`` / ``git diff``), refuses before any write, then appends
one reserved row (`trail.log_decision_once`, idempotent per repo, base, head and findings digest) and approves the head's
Harness digest. Mechanical Verification matches it through `trail.loosening_acceptance.journey_acceptances`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..config.config import get_repo, in_worker_context, registered_repo_for_path
from ..foundation.git_cli import run_git_ro
from ..foundation.validators import validate_full_sha, validate_repo_path
from ..foundation.vocabulary import JOURNEY_ACCEPTANCE_ACTOR, JOURNEY_ACCEPTANCE_DECISION
from ..harness.approval import (
    OWNER_ONLY_ERROR, HarnessOwnerOnlyError, approve_harness, compute_harness_command_digest, read_harness_at_ref,
)
from ..harness.journey_acceptance import (
    build_acceptance_evidence, companion_path_errors, upgrade_path_violations, validate_allowed_paths,
)
from ..harness.markdown import effective_hooks_and_phases, split_sections
from ..harness.reports import declared_journeys, journey_loosening, pinned_paths
from ..harness.schema_parts.constants import validate_ref
from ..harness.schema_parts.glob_fields import any_match
from ..trail.countersign import validate_countersign_why
from ..trail.decisions import log_decision_once
from ..trail.loosening_acceptance import journey_acceptance_id

def _commit(root: Path, ref: str, what: str) -> str:
    proc = run_git_ro(["rev-parse", "--verify", "-q", "--end-of-options", f"{ref}^{{commit}}"], cwd=root,
                      capture_errors=True)
    sha = proc.stdout.strip() if proc.returncode == 0 else ""
    if not sha:
        raise ValueError(f"{what} {ref!r} does not resolve to a commit in {root}")
    return validate_full_sha(sha, what)


def _diff(root: Path, spec: list[str]) -> list[str]:
    proc = run_git_ro(["diff", "--name-only", "-z", "--no-renames", *spec, "--"], cwd=root, text=False,
                      capture_errors=True, timeout=60)
    if proc.returncode != 0:
        raise ValueError("the changed files between the base and the head could not be listed")
    return sorted({p.decode("utf-8", "surrogateescape") for p in proc.stdout.split(b"\0") if p})


def _hooks(root: Path, sha: str) -> list[Any]:
    """The effective hooks of the Harness committed at ``sha`` (read with `git show`, never the working tree)."""
    manifest, md, _ = read_harness_at_ref(root, sha)
    return effective_hooks_and_phases(manifest, split_sections(md) if md is not None else None)[0]


def _loosening(root: Path, base: str, head: str, allowed: list[str]) -> list[dict[str, str]]:
    """The head's journey loosening against the base, exactly as Mechanical Verification computes it on a clean
    checkout of ``head`` (committed Harnesses, ``base..head`` changed paths); `ValueError` for a product Change,
    one whose other changed files are not exactly the owner-named ``allowed`` companions."""
    base_hooks, head_hooks = _hooks(root, base), _hooks(root, head)
    loosened = journey_loosening(base_hooks, head_hooks, _diff(root, [base, head]), match=any_match)
    if not loosened:
        raise ValueError(f"the head {head[:12]} loosens no journey contract against the base {base[:12]}: there is "
                         "nothing to accept")
    pinned = pinned_paths(*(c for hooks in (base_hooks, head_hooks)
                            for _, c in declared_journeys(hooks)[0].values()))
    error = companion_path_errors(upgrade_path_violations(_diff(root, [f"{base}...{head}"]), pinned, any_match),
                                  allowed)
    if error:
        raise ValueError(error)
    return loosened


def accept_journey_loosening_change(repo: Any, *, ref: Any, base_ref: Any, why: Any,
                                    allowed_paths: Any = None) -> dict[str, Any]:
    """Owner-only: record one reserved ``journey_contract_acceptance`` row bound to (repo, base SHA, head SHA,
    journey-findings digest, head Harness approval digest, owner-named companion ``allowed_paths``, ``why``), then
    approve the head's Harness digest.

    Refused (`HarnessOwnerOnlyError` / ``ValueError``, nothing written) in any worker context, for a blank ``why``,
    an unregistered Repository, a ``ref`` that is not a full commit SHA, SHAs that do not resolve, a head without
    journey loosening, or a Change touching any file outside `.factonio/` and the base / head journeys' ``probe`` /
    ``fixtures`` unless ``allowed_paths`` names exactly those files (no glob, directory or unchanged file). A repeat
    returns the existing decision (``status: existing``) and re-approves the same digest."""
    if in_worker_context():
        raise HarnessOwnerOnlyError(OWNER_ONLY_ERROR)
    why_text = validate_countersign_why(why)
    allowed = validate_allowed_paths(allowed_paths)
    entry = (get_repo(repo) or registered_repo_for_path(repo)) if isinstance(repo, str) and repo.strip() else None
    if not entry or not entry.get("path") or not entry.get("repo"):
        raise ValueError(f"Repository {repo!r} is not registered with Factonio")
    full_repo = validate_repo_path(entry["repo"])
    root = Path(str(entry["path"])).expanduser()
    if not root.is_dir():
        raise ValueError(f"Registered repo {repo!r} has no local checkout at {root}")
    head = _commit(root, validate_full_sha(ref, "--ref"), "--ref")
    base = _commit(root, validate_ref(base_ref), "--base")
    loosened = _loosening(root, base, head, allowed)
    manifest, md, _ = read_harness_at_ref(root, head)
    digest, _ = compute_harness_command_digest(manifest, md)
    evidence = build_acceptance_evidence(repo=full_repo, base_sha=base, head_sha=head, loosened_journeys=loosened,
                                         approval_digest=digest, allowed_paths=allowed)
    row, status = log_decision_once(
        JOURNEY_ACCEPTANCE_DECISION, repo_slug=str(entry["slug"]), phase="harness", actor=JOURNEY_ACCEPTANCE_ACTOR,
        why=why_text, evidence=evidence, result="accepted",
        existing=lambda conn: journey_acceptance_id(conn, repo=full_repo, base_sha=base, head_sha=head,
                                                    findings_digest=evidence["findings_digest"]))
    approval = approve_harness(str(entry["slug"]), ref=head, expected_digest=digest)
    keys = ("base_sha", "head_sha", "findings_digest", "loosened_journeys", "allowed_paths")
    acceptance = {"decision_id": row["id"], "status": status, **{k: evidence[k] for k in keys if k in evidence}}
    return {**approval, "journey_acceptance": acceptance}
