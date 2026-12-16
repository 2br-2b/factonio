"""Bundled skill contracts: phrases each SKILL.md must keep."""

from __future__ import annotations

from typing import Any

from .barrier_argv import normalize_phase


# --- Skill contract rubric -------------------------------------------------------------

# Exact phrases each bundled SKILL.md must keep so its verification contract cannot silently
# erode in a trim: Mechanical Verification no-rerun / Exploratory-Checks-only rules, the `.factonio/formal/` audit,
# executable-checks-over-agent-prose rules, and onboard's Adopt-First / owner-approval rules. Directive rules pin whole
# sentences (verb included) so a reversed or negated instruction fails, not just a deleted one.
SKILL_CONTRACTS: dict[str, tuple[tuple[str, str, tuple[str, ...]], ...]] = {
    "define": (
        ("executable_checks_over_prose", "Plans enforceable rules as executable checks, never new agent prose", (
            "**Executable checks over agent prose:** never plan new agent-facing prose (`AGENTS.md`, rules, skills,"
            " architecture markdown) restating code, types, or file layouts or covering a mechanically enforceable"
            " invariant; assign enforceable rules to executable rungs (types, lints, AST/architecture checks, tests, or"
            " `.factonio/` hooks) and delete superseded prose.",
        )),
        ("planned_units_match_dag", "Reports planned_units matching the spec.md Task DAG", (
            "`planned_units`: integer `>= 1` matching `spec.md` Units",
        )),
        ("journey_contracts_inherited", "Inherits journey contracts; never proposes relaxing one", (
            "**Journey contracts:** inherit the Card's journeys, list affected ones in `spec.md`, ask the owner"
            " about coverage gaps, never propose relaxing one; `perf` benchmarks with its `probe`.",
        )),
    ),
    "build": (
        ("complete_in_scope_change", "Reaches every affected place and adds nothing unrequested; no listing ritual", (
            "**Complete, in-scope change:** the change reaches every affected caller, test, fixture, config and"
            " export, breaks nothing users rely on, and adds nothing unrequested.",
        )),
        ("retry_continues_same_change", "A Retry resumes or cold-restarts the same Change, never a second one", (
            "- **Resume** when state is coherent (builds, tests run, PR matches); never open a second PR.",
            "reuse the PR (`--force-with-lease`).",
        )),
        ("executable_guards_over_prose", "Prefers executable guards over growing agent-facing prose", (
            "**Executable guards over prose:** prefer executable guards (types, lints, AST/architecture checks, tests)"
            " over adding or growing agent-facing prose; delete prose superseded by new checks; keep remaining"
            " agent-facing text to concise, irreducible judgment calls.",
        )),
        ("fail_closed_validation_and_keys", "Scrubs validation errors and never masks canonical null with legacy keys", (
            "; never echo raw untrusted/sensitive inputs in validation errors unscrubbed or let nullish-coalescing (`??`)"
            " fallbacks onto retired/legacy keys mask explicit canonical `null`/invalid values.",
        )),
        ("journey_contracts_never_edited", "Never edits journey contracts, probes or fixtures", (
            "**Journey contracts:** never edit one, its `probe` or `fixtures` (no Specification authorizes it);"
            " block `needs_input` instead.",
        )),
    ),
    "verify-code": (
        ("mechanical_verify_no_rerun", "Never re-runs deterministic checks a pinned Mechanical Verification receipt proved", (
            "### Mechanical Verification Receipt: No Duplicate Deterministic Work", "`## Mechanical Verification Receipt`",
            "exact target `head_sha`", "**DO NOT re-run** the full unit test suite, `ruff`, `mypy`, `compileall`",
            "`code_health`, `mutation`, `property_test` and `formal_spec` hooks",
            "**targeted reproduction commands**", "`mechanical_verify_receipt`",
        )),
        ("formal_gate_integrity", "Audits .factonio/formal/ edits in the Gate-Integrity Audit", (
            "**`.factonio/formal/` audit:**", "`formal_spec` hook in `.factonio/harness.json`",
            "Quint/TLA+ invariant", "dropped `covers` glob", "weakened trace replay assertion",
            "`mutation_proof` broken variant", "`sensitivity_probes`", "`sync_commit` bump without matching re-proof",
            'unauthorized gate loosening -> `verdict: "reject"`',
        )),
        ("agent_prose_bloat_audit", "Flags agent-facing prose that should be an executable check", (
            "**Agent-facing prose audit:** flag added or bloated agent-facing prose (`AGENTS.md`, rules, skills,"
            " architecture markdown) restating code/types/file layouts or documenting a mechanically enforceable rule"
            " instead of encoding it in executable checks.",
        )),
        ("journey_probe_fidelity", "Judges journey probe fidelity beyond mechanical loosening", (
            "**Journey probe fidelity:** a changed journey `probe`/`fixtures` must observe the real end boundary,"
            " label proxies honestly and use a realistic workload; weakening a contract is `reject` absent an"
            " owner `accepted_journey_loosening`.",
        )),
    ),
    "verify-behavior": (
        ("exploratory_checks_only", "Runs only Exploratory Checks under a pinned Mechanical Verification receipt", (
            "## Exploratory Checks Only When Mechanical Verification Receipt Present", "`## Mechanical Verification Receipt`",
            "exact target `head_sha`",
            "**DO NOT re-run the baseline**",
            "the declared Doctor, `.factonio/` hook, read-only probe and formal-spec commands, run as declared",
            "ONLY the non-deterministic **Exploratory Checks**", "**every prose scenario**",
            "with a varied environment (`PATH`, env vars), flags (`-run`, `-count`, `-shuffle`), injected faults or isolated inputs",
            "a scenario is never `inconclusive` merely because it runs a test command", "UI/visual fidelity",
            "`blackbox_mode: mechanical_only`", "Behavior Check is skipped entirely", "`mechanical_verify_receipt`",
        )),
        ("journey_independent_evaluation", "Evaluates journey evidence independently where reachable", (
            "**Journey contracts:** where reachable, re-run each journey `probe` and evaluate its evidence"
            " yourself (`harness journeys . --evidence <file>`); never trust a probe's statistic.",
        )),
        ("journey_fidelity_review", "Judges journey fidelity code-blind: real outcome, proxy honesty, workload", (
            "Judge fidelity (reference): real outcome, honest proxy, realistic workload.",
        )),
    ),
    "orchestrator": (
        ("mechanical_verification_gate", "Runs zero-LLM Mechanical Verification before AI Verification", (
            "**Mechanical Verification (zero-LLM):**", "local Harness + Formal Check at the exact `head_sha`",
            "`gate_verify_on_ci` (`auto` | `always` | `never`, default `auto`)", "`mechanical_verify` receipt",
            "fails fast with zero cards", "**AI Verification:**", "Exploratory Checks only",
            "neither repeats Mechanical Verification checks", "derived from the passing receipt",
        )),
    ),
    "onboard": (
        ("adopt_first", "Wraps the Repository's own commands verbatim instead of inventing parsers or commands", (
            "**Adopt first:** wrap the Repository's own commands (task runner targets, CI job steps, environment"
            " manager tasks) as hooks verbatim; never write new parsers, override its workflows, or invent commands it"
            " does not already run.",
        )),
        ("owner_approval_before_execution", "Runs no Repository command before the owner approves the Harness", (
            "**Owner approval before execution:** never run Doctor, hooks or read-only probes before the owner runs"
            " `hermes factonio harness approve <repo>`; an agent never approves on the owner's behalf.",
        )),
        ("gap_upgrade_via_clarify", "Upgrades each audit gap only on the owner's batched clarify answer", (
            "Present each `gap` / `optional_only` category and each toolkit opportunity in `gap_report` through one"
            " batched `clarify` call whose choices follow its `actions` order (recommended first): adopt the existing"
            " Repository tool, scaffold the Factonio default starter, migrate to the recommended Top-4 toolkit, or"
            " record a schema-v4 `gap_waiver` with the owner's rationale; nothing in the Repository is edited without that"
            " answer.",
        )),
        ("journey_discover_ask_adopt", "Discovers journeys and asks the owner; never invents budgets", (
            "**Journey contracts:** find existing latency expectations and probes, ask the owner in the 3b batch,"
            " never invent a target or budget (reference §8).",
        )),
    ),
}


def score_skill_contract(skill: str, text: str) -> dict[str, Any]:
    """Check one SKILL.md text against its phase contract: ``{skill, ok, passed, failed, checks}``.

    Each check lists its ``missing`` phrases; a phase without a contract has no checks and is ``ok``.
    """
    canon = normalize_phase(skill)
    if not isinstance(text, str):
        raise ValueError(f"skill text must be a string, got {type(text).__name__}")
    checks = []
    for cid, desc, phrases in SKILL_CONTRACTS.get(canon, ()):
        missing = [phrase for phrase in phrases if phrase not in text]
        checks.append({"id": cid, "description": desc, "passed": not missing, "missing": missing})
    failed = [c["id"] for c in checks if not c["passed"]]
    return {
        "skill": canon,
        "ok": not failed,
        "passed": [c["id"] for c in checks if c["passed"]],
        "failed": failed,
        "checks": checks,
    }
