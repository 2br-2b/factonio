"""Shared helpers: the call-time ``facade()`` seam resolver, mode/delivery contracts and Unit stamp helpers."""

from __future__ import annotations

import logging
import re
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, Mapping, Optional

from ..config.config import resolve_phase_model, resolve_publish_policy, run_data_dir
from ..foundation.registries import resolve_repo_forge_id
from ..repos.forge import repo_forge, repo_identity
from ..summaries import enqueue_best_effort, stable_unit_key, unit_entity_key
from ..foundation.validators import validate_unit_slug
from ..verification.panel import parse_unit_slug, unit_slug_anywhere


def facade() -> ModuleType:
    """The ``orchestrator`` package module, resolved at call time so `mock.patch` seams reach every caller."""
    return sys.modules[__name__.rpartition(".")[0]]


logger = logging.getLogger("factonio.orchestrator")


BENCHMARK_PRE_OPT_QUESTIONS: tuple[str, ...] = (
    "Which user-visible or SLO metric is too slow or too costly, and what are the current and target numbers?",
    "Is there a reproducible benchmark on fixed, realistic input that measures that metric today?",
    "Where does the time or memory actually go: what does a profiler (not intuition) show as the hot path?",
    "Is the bottleneck in our code, or in I/O, the network, a dependency, or the environment?",
    "What is the best-case bound, and how much of the gap is realistically recoverable?",
    "Which correctness contracts (outputs, ordering, errors, precision) must stay identical after the change?",
    "What complexity or maintenance cost is acceptable for the gain, and what result means stop?",
)


BENCHMARK_MEASUREMENT_MANTRAS: tuple[str, ...] = (
    "No baseline, no optimization: measure before changing anything.",
    "Same input, same machine, same build: compare before and after on identical inputs.",
    "Warm up, then repeat: report median and variance over N runs, never a single sample.",
    "Change one thing at a time and re-measure after each change.",
    "Profile, don't guess: attribute every gain to the hot path the profiler showed.",
    "A faster wrong answer is a regression: correctness tests pass before and after.",
    "Record the exact benchmark command, environment, and raw numbers so anyone can reproduce them.",
)


def has_design_artifacts(workstream: str) -> Optional[Path]:
    """Return the run's design/ directory if Design produced files there, else None."""
    d = run_data_dir(workstream) / "design"
    if d.is_dir():
        try:
            if any(p.name != ".gitkeep" for p in d.iterdir()):
                return d
        except OSError:
            pass
    return None


def phase_model_kwargs(phase: str, repo_slug: str, subphase: Optional[str] = None) -> dict[str, Any]:
    resolved = resolve_phase_model(phase, repo_slug=repo_slug, subphase=subphase)
    model = resolved.get("model")
    provider = resolved.get("provider")
    effort = resolved["reasoning_effort"]
    if not model:
        return {"model_override": None, "provider_override": None, "reasoning_effort": effort, "resolved": resolved}
    return {
        "model_override": model,
        "provider_override": provider or None,
        "reasoning_effort": effort,
        "resolved": resolved,
    }


def verification_gap_section(escaped_from: str) -> str:
    """Required Define-card section for regressions that escaped a passed Verification."""
    return (
        f"## Verification Gap Analysis (required)\n"
        f"This regression escaped Verification card `{escaped_from}`. Before the task DAG, `spec.md` MUST include a "
        f"`## Verification Gap Analysis` section that analyzes BOTH independent verification lanes "
        f"(naming a single gate, or CI alone, is not sufficient):\n"
        f"1. Why Code Check missed the bug: the code-level check, edge case, or blast-radius invariant that "
        f"failed to catch it.\n"
        f"2. Why Behavior Check missed the bug: the observable behavior, acceptance criterion, or hidden scenario "
        f"gap that failed to catch it.\n"
        f"3. Proposes the cheapest durable structural prevention using the `/correct` enforcement ladder "
        f"Architecture -> Types -> Lint/CI check naming the fix -> Behavioral test -> Skill text last.\n"
        f"4. Proves the proposed check fails against the original escaped failure before the fix (and passes after), "
        f"recording the exact command, and adds a new hidden black-box scenario reproducing the escape "
        f"(never referenced from `spec.md`).\n"
    )


def bug_repro_contract(repro_dir: Optional[Path]) -> str:
    """Pure: the Definition-only `## Bug Regression Contract` (failing public-boundary test in `repro/`)."""
    target = f"`{repro_dir}`" if repro_dir is not None else "`runs/<workstream>/repro/`"
    return (
        "## Bug Regression Contract\n"
        f"1. Author ONE self-contained failing regression test into {target} that exercises the bug through a "
        "public boundary (CLI, HTTP API, or documented entrypoint). Never write to, commit in, or mutate the "
        "repository checkout; probe in your own `git clone` or `git worktree` of it, so the role-drift guard sees "
        "every edit.\n"
        "2. Prove it fails on the current base checkout (read-only) and record the exit code.\n"
        "3. Add `## Failing Regression Test` to `spec.md` with: the exact artifact path, the intended repo "
        "destination path, the exact run command, and the observed failing exit code plus a 1-line error "
        "signature on base.\n"
        "4. This regression test is shared with Build and Code Check; keep the hidden black-box bug "
        "checks distinct from it, and keep `spec.md` and the regression test free of `holdout/` references.\n"
        "5. Complete with `repro_test_path`, `repro_command`, and `repro_base_exit_code` in metadata.\n"
    )


def mode_contract_section(mode: str, *, report_path: Optional[Path] = None, repro_dir: Optional[Path] = None) -> str:
    """Mode-specific card section for `bug`, `refactor`, `perf`, and `investigate` workstreams ("" otherwise)."""
    if mode == "bug":
        return bug_repro_contract(repro_dir)
    if mode == "refactor":
        return (
            "## Refactor Contract (behavior preservation)\n"
            "1. Pin current behavior BEFORE any internal edit: identify the existing contract/characterization "
            "tests covering every touched public surface (functions, CLI output, API responses, schemas, "
            "persisted data); add missing characterization tests first and prove they pass on the base.\n"
            "2. Pinned tests stay byte-for-byte unchanged through the refactor; editing or loosening one is a "
            "behavior change that needs explicit spec authorization.\n"
            "3. Code Check verifies zero unintended behavioral drift: same inputs give the same outputs, errors, "
            "and side effects before and after.\n"
        )
    if mode == "perf":
        questions = "\n".join(f"{i}. {q}" for i, q in enumerate(BENCHMARK_PRE_OPT_QUESTIONS, 1))
        mantras = "\n".join(f"{i}. {m}" for i, m in enumerate(BENCHMARK_MEASUREMENT_MANTRAS, 1))
        return (
            "## Performance Contract (benchmark-checklist)\n"
            "State in `spec.md` (or in the PR body when Definition is skipped): the user-visible operation and its "
            "metric, a representative workload, the measured baseline, the owner's target, the correctness "
            "constraints, and the exact reproducible before/after comparison command. Code Check compares "
            "before/after benchmarks on identical inputs, checks warmup and variance, and rejects any correctness "
            "regression.\n\n"
            "### Optional references (not extra deliverables)\n"
            f"Questions some optimizations need:\n{questions}\n\n"
            f"Measurement practices:\n{mantras}\n"
        )
    if mode == "investigate":
        return (
            "## Investigation Contract (read-only)\n"
            "This is a strictly read-only forensic / root-cause investigation.\n"
            f"- Write the findings ONLY to `{report_path}` (symptom, reproduction, root cause with file/symbol "
            "evidence, ruled-out causes that matter with their evidence, and recommended next workstream).\n"
            "- Do NOT edit, create, or delete repository source files; do NOT commit, push, create branches, "
            "or open pull requests. Speculative fixes are forbidden.\n"
            "- Do not author a Task DAG or spawn Implementation cards. If a fix is warranted, recommend a "
            "follow-up `bug`, `feature`, `refactor`, or `perf` workstream in the report.\n"
            "- Probes run in a scratch directory or a throwaway clone, never in the registered checkout.\n"
        )
    return ""


def _self_hosted(repo: Mapping[str, Any]) -> bool:
    """Whether the entry names any host other than ``github.com`` (a malformed one counts: fail closed)."""
    host = repo.get("host")
    return host is not None and not (isinstance(host, str) and host.strip().lower() in ("", "github.com"))


def completion_contract_for_repo(repo: dict[str, Any]) -> str:
    """Use the native Hermes Kanban GitHub PR contract only for ``github.com`` repos whose branch protection
    defines required checks.

    ``publish_policy: ask`` always yields ``"local-only"``: the card delivers a verified local branch and no Change
    exists until an explicit ``factonio_publish_change``. Every non-``github.com`` repository (``gitlab``, a
    self-hosted GitHub Enterprise host, or ``local``) also yields ``"local-only"``: Kanban's checker only speaks
    github.com, and Factonio's Forge Adapter owns their remote CI gating. Invalid policy or forge raises.
    """
    if resolve_publish_policy(repo=repo) == "ask":
        return "local-only"
    if resolve_repo_forge_id(repo) != "github" or _self_hosted(repo):
        return "local-only"
    ci_mode = str(repo.get("ci_contract") or "auto").lower()
    if ci_mode == "local-only":
        return "local-only"
    if ci_mode == "github" or (ci_mode == "auto" and repo.get("has_required_checks")):
        return str(repo["repo"])
    return "local-only"


def local_only_delivery_section(base_branch: str) -> str:
    """Implementation-card section for ``publish_policy: ask``: commit locally, never push or open a PR."""
    return (
        "## Local-Only Delivery (publish_policy: ask)\n"
        "This repository requires an explicit publish approval, so these rules replace the skill's publish steps. "
        "Deliver a verified local branch only:\n"
        "1. Commit on this local worktree branch. Do NOT run `git push` and do NOT open a pull / merge request: no "
        "remote branch, no Change on the forge, and no `factonio_change_gate` from this card.\n"
        "2. The repository's local build, lint and test commands (and the `.factonio/` harness when present) pass "
        "at the committed head.\n"
        "3. Prepare a concise PR briefing (suggested: <= 40 lines; Why / What changed / Scope / Tradeoffs / Blast "
        "Radius / Verification) without publishing it.\n"
        f"4. Report in `kanban_complete` metadata: `branch` (this worktree branch), `base_branch` (`{base_branch}`), "
        "`head_sha` (the full `git rev-parse HEAD`), `pr_title`, and `pr_body` (the briefing), plus `repo` and "
        "`checks_run`.\n"
        "The orchestrator verifies this exact local `head_sha` (`factonio_spawn_verify` with `branch` + `head_sha`) "
        "and publishes it only after explicit approval with `factonio_publish_change`.\n"
    )


# Stands in for the worker's worktree branch (unknown until Hermes creates the card); '+' never occurs in a
# repository path, and the shell-quoted placeholder is swapped for a `git branch --show-current` substitution.
_CURRENT_BRANCH_PLACEHOLDER = "factonio+branch"


def forge_publication_section(repo: Mapping[str, Any], base_branch: str) -> str:
    """Build-card section for ``publish_policy: auto``: the forge's exact create command
    (`ForgeAdapter.card_snippets`: ``gh pr create`` / ``glab mr create``, host-pinned); ``""`` when it has none."""
    snippets = repo_forge(repo).card_snippets(
        repo_identity(repo), branch=_CURRENT_BRANCH_PLACEHOLDER, base_branch=base_branch
    )
    if not snippets.create_change:
        return ""
    create = snippets.create_change.replace(_CURRENT_BRANCH_PLACEHOLDER, '"$(git branch --show-current)"')
    return (
        f"## Change Publication (forge: `{resolve_repo_forge_id(repo)}`)\n"
        f"Push this worktree branch (`git push -u origin HEAD`), then open the Change against `{base_branch}` with "
        "this command from the worktree, adding your title and a concise briefing:\n"
        f"```sh\n{create}\n```\n"
        "Record `pr_number` (the Change number), `published_pr` (its URL), `head_sha`, and `repo` in completion "
        "metadata.\n"
    )


def unit_line(unit: Optional[str]) -> str:
    """The ``- Unit:`` card header stamp parsed by `verification.parse_unit_slug` (\"\" when unset)."""
    return f"- Unit: `{unit}`\n" if unit is not None else ""


def optional_unit(unit: Any) -> Optional[str]:
    return None if unit is None else validate_unit_slug(unit)


def unit_field(unit: Optional[str]) -> dict[str, Any]:
    """Additive ``unit`` result / evidence key; ``{}`` keeps legacy keys unchanged."""
    return {} if unit is None else {"unit": unit}


def strict_flag(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean; got {value!r}")
    return value


def require_unit_stamp(text: str, unit: Optional[str], where: str) -> None:
    """Fail closed unless ``text`` parses (`verification.parse_unit_slug`, header only, and
    `verification.unit_slug_anywhere`, whole text) to exactly ``unit`` (``None``: unstamped).

    A conflicting, duplicated-but-different or malformed ``- Unit:`` line would make a Build card parse as another
    Unit or as unstamped, escaping the unified Retry budget.
    """
    found = parse_unit_slug(text)
    if found == unit:
        found = unit_slug_anywhere(text)  # a stray stamp below the header still fails closed
    if found != unit:
        raise ValueError(
            f"{where} carries a `- Unit:` stamp that parses as {found!r}, not the requested unit {unit!r}; "
            "remove `- Unit:` lines from the supplied text and pass `unit` instead."
        )


def require_supplied_unit_stamp(unit: Optional[str], *texts: Any) -> None:
    """Before any side effect: caller-supplied text must not add or contradict the card's ``- Unit:`` stamp."""
    supplied = "\n".join(t for t in texts if isinstance(t, str))
    require_unit_stamp(unit_line(unit) + supplied, unit, "Supplied card text")


def enqueue_unit_name(repo_slug: str, workstream: str, *, unit: Optional[str], card_id: str, title: str,
                      work: str) -> None:
    """Opt-in `unit_name` keyed by the Build card's `stable_unit_key` (``unit:<slug>``, else ``card:<id>``)."""
    key = stable_unit_key(unit_slug=unit, earliest_impl_card_id=card_id)
    if key is not None:
        enqueue_best_effort("unit_name", unit_entity_key(workstream, key), {"title": title, "unit": unit, "work": work},
                            repo_slug=repo_slug)


def shell_block(command: str) -> str:
    longest = max((len(m) for m in re.findall(r"`+", command)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}sh\n{command}\n{fence}\n"


def mapping_or_empty(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}
