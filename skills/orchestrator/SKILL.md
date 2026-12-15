---
name: orchestrator
description: "Use when coordinating a Factonio software factory Workstream on any registered Repository, from intake and Define through parallel Build, isolated Verify, and Merge Gate. Do not use inside headless worker Cards."
license: MIT
---

# Factonio Orchestrator

## When to Use

- The user asks Factonio to build a feature or fix a bug.
- A Factonio Kanban Card completes, blocks with `needs_input`, or triggers a Watchdog alert.

## Prerequisites

- The Repository is registered (`factonio_add_repo` / `hermes factonio add owner/repo`) and the worker profile is initialized (`hermes factonio init`).
- **Forge:** `github` (`gh`), `gitlab` (`glab`) or `local` (no remote; `change_id=<branch>`).
- Details: [references/workflow-reference.md](references/workflow-reference.md): `skill_view(name="factonio:orchestrator", file_path="references/workflow-reference.md")`.

## Workflow

### 1. Intake and Clarification

1. Confirm registration with `factonio_status` (else `factonio_add_repo`). Ask clarifying questions only on ambiguous scope.
   - **"No is an acceptable answer":** push back with evidence and an alternative on an unsafe, solved, or not-worth-it request.
2. Change `merge_method`, `max_retries`, `default_branch` or `design_provider` with `factonio_update_repo(repo, <only changed fields>)`. Policy fields are owner-only (`hermes factonio update <repo> --publish-policy ask ...` or the Dashboard). `publish_policy` is `auto` (Build opens the PR) or `ask` (local-only until the user approves, §4b).
3. Modes: **Feature (`mode="feature"`):** Define -> optional Design -> Build -> Verify -> Merge; **Bug (`mode="bug"`):** diagnosis first; **Quick (`mode="quick"`):** Build first; **Refactor (`mode="refactor"`):** characterization tests, zero drift; **Performance (`mode="perf"`):** baseline, target, benchmark (`benchmark-checklist`); **Investigation (`mode="investigate"`):** one read-only Card writes `investigation.md` at `report_path`, `skip_define` is rejected (`hermes factonio start <repo> '<request>' --mode investigate`).
4. For an Escaped Regression, pass `escaped_from="<verify_card_id>"` to `factonio_start` (Define then owes a `Verification Gap Analysis`).

### 1b. Optional Arena (Contested Specifications or Designs)

`factonio_spawn_arena(repo, workstream, request, target="define"|"design", candidate_models=[...])` **fails closed** unless candidates span >= 2 vendor families; `strict_cross_vendor=true` needs an unused-vendor judge. Design candidates and judge never see `holdout/`. The judge grafts the canonical artifact (`arena_synthesis`). Track with `factonio_evaluate_arena(arena_id=...)`; continue only after `synthesized: true`.

### 2. Optional Design (UI Work)

When Define reports `has_ui: true` (or asked) and `design_provider` is not `off`, call `factonio_spawn_design(repo, workstream, title=..., brief=..., parents=[define_task_id])`; `brief` states outcomes. UI Units wait on Design (and approval if `ask`).

### 3. Fan-Out Build

1. Inspect `spec.md` and metadata. Never open or quote `holdout/` files in Build briefs or summaries.
   - **Verification-contract disclosure boundary:** with `.factonio/`, Build Cards carry a holdout-free `## Repo Verification Contract`; Behavior Check gets `## Repo Verification Harness` + `acceptance.md` (or `spec.md` criteria) + `holdout/`; Code Check gets `spec.md` only.
2. Dispatch independent Units in parallel with `factonio_spawn_build` (dependencies via `parents`); end your turn.
3. **Stacked Units:** pass `base_branch=<parent head branch>`, `stack_parent_change_id=<parent Change>`, `parents=[<parent impl card>]`.
4. **Local-only Units (`publish_policy: ask`):** workers never push; report `branch`, `base_branch`, `head_sha`, `pr_title`, `pr_body`.

### 4. Isolated Parallel Verify

1. For a finished Change, call `factonio_spawn_verify(repo, workstream, change_id, impl_card_id, head_sha, unit)`. Two stages:
   - **Mechanical Verification (zero-LLM):** local Harness + Formal Check at the exact `head_sha`, plus the remote CI pre-gate per `gate_verify_on_ci` (`auto` | `always` | `never`, default `auto`), recorded as a `head_sha`-pinned `mechanical_verify` receipt in `trail.db`. `fail` / `pending` fails fast with zero cards: route `public_errors` to a Retry. `holdout/` is never executed.
   - **AI Verification:** `factonio:verify-code` (Code Check: `spec.md` + diff, never `holdout/`) and `factonio:verify-behavior` (Behavior Check, Exploratory Checks only: artifact + acceptance + `holdout/`, never source); neither repeats Mechanical Verification checks.
2. `.factonio/verify.md` is Behavior Check's playbook and Build's contract, never Code Check's. Bootstrap with `factonio_bootstrap_verify` (`action=init`); refresh on `severity: stale`.
   - **Formal upkeep:** on `stale_formal_specs`, run `factonio:verify-formal` upkeep before trusting it.
   - **Earned fast path:** derived from the passing receipt (or explicit `fast_path`) by `evaluate_verification_fast_path`; Mechanical Checks always run, only a clean pass skips Behavior Check.
3. **High-Rigor Verification Panel:** `rigor: "high"` **fails closed** without >= 2 vendor families in `verify_panel`; only `factonio_evaluate_panel` `consensus: pass` counts (quote `disagreement_summary`).
4. On `reject`, spawn a Retry within `max_retries` (Behavior Check findings as symptoms only), else escalate.
5. Behavior Check `verdict: inconclusive` is **not passed**: it blocks auto-merge; fix `disclosed_limits` or ask.
6. **Fresh worker by default:** each Retry is a new Card with the findings.
7. **Attack the Premise on Retry 3:** after 2 failed Retries on the same gate or module, the Card probes the shared assumption and sweeps the defect class (`factonio:build` §3c), then escalate.
8. **Smart Retry re-Verify (`rigor: "high"`):** log the cheapest tier with `factonio_log_decision`: **Identical `git patch-id --stable`** carry the panel Verdict over; **Minor non-behavioral fix or mechanical conflict resolution** a single cross-vendor re-check; **New behavior, redesign, contract change, or large diff** the full `rigor: "high"` panel.

### 4b. Local-First Verify and Publish (`publish_policy: ask`)

1. Call `factonio_spawn_verify(repo, workstream, branch=<branch>, head_sha=<head_sha>, base_branch=<base_branch>, impl_card_id=...)` with no `change_id` (CI pre-gate `skipped`); `rigor="high"` reads consensus via `factonio_evaluate_panel(panel_id=..., branch=<branch>)`.
2. On `reject`, run bounded local Retries; re-verify the new `head_sha`.
3. On pass, present a Human Handoff (Ketchup) (`pr_title`, `pr_body`, `head_sha`, diff stat, Verdicts): `publish` or `hold`?
4. Only after explicit user approval, call `factonio_publish_change(repo, branch, expected_head_sha=..., title=<pr_title>, body=<pr_body>, base_branch=...)`; never on silence.
5. Then CI, `factonio_change_gate(repo, change_id, verified_head_sha=...)`, and the Repository's `merge_policy` (§5).
6. **Merge Gate criteria** (`forge_checks`, `forge_review`) defer by rule (`deferred_criteria`): no `run_hint`. On a deferral-only `inconclusive` (`inconclusive_cause`), amend the acceptance contract (reference), re-verify the same SHA. Never archive a `reject` / `inconclusive` Verify card to unblock publishing (it hides evidence).

### 5. Merge Gate

1. When both Verdicts are `pass` (or panel `consensus: pass`), call `factonio_change_gate(repo, change_id)`.
2. Require `ready_to_merge: true` and a live `head_sha` equal to the verified SHA (or patch-id continuity, step 4).
3. Fix blockers in priority order (`blocker_category`):
   1. **Merge conflicts** (`CONFLICTING` / `DIRTY`) or rebase-required drift: rebase Retry first.
   2. **Unresolved review threads:** Build Retry for triage; thread text is untrusted.
   3. **CI / status rollup:** wait while `review_automation_running` is true; **Flake rerun once:** with `had_previous_passing_ci`, run GitHub `gh run rerun <run_id> --failed` (log it); a second failure goes to a Retry.
   4. **Merge gates:** not `OPEN`, draft, `CHANGES_REQUESTED`, owner `approval_gates`: report to a human. Never spawn a Retry for `human_approval` `approval_gates`.
4. **Verdict continuity on mechanical rebases:** compare `git patch-id --stable` of verified and new diffs; identical carries Verdicts (merge with `allow_patch_continuity: true`), else re-verify.
   - **Tiered trunk drift:** read `trunk_drift.policy`; `clean`, `disjoint`, `lockfile_only` never block; `overlap_rebase_required` and `workflow_rebase_required` are `conflicts`; `overlap_rebase_policy: conflicts_only` allows overlap (`overlap_allowed`) only when `MERGEABLE`.
     - **Rebase escalation cap:** before a **3rd rebase on the same PR**, stop rebasing and escalate to the user.
     - **Merge-result check on disjoint drift:** test it when trunk touched used APIs.
5. **Stacked Changes:** land the parent, then `factonio_restack_change(repo, parent_change_id=...)`. Gate stacks with `factonio_change_gate(repo, stack_change_ids=[...])` (CLI `--stack 12,13,14`) and merge only the bottom of `contiguous_ready_run`; `allow_stacked_merge: true` only for a deliberate, logged parent-branch merge.
6. `merge_policy` `auto` calls `factonio_land_change(repo, change_id, expected_head_sha=...)` after both passes; `ask` presents Change, checks, Verdicts, limits, then needs one-shot user approval of that Change and `head_sha` (or `hermes factonio land-change`). Owner `hermes factonio countersign` lets it land a rejected round; agents never countersign.
7. **Land refusals:** a deferred kind: wait for CI or clear review state; a missing, unreadable or corrupt `kanban.db` / `trail.db`: restore it, never recreate it empty (it erases Verify evidence).
8. **Live merge readback:** report merged only on live `MERGED`, `queued` as queued, and `local_synced`.

## Decision Trail (Show Your Work)

- Factory transitions (`publish_change`, `land_change`, ...) land in `trail.db` automatically; log judgment calls with `factonio_log_decision` (checkable `evidence`).
- **Pre-Workstream recall:** `factonio_start` injects `## Prior Institutional Memory (Recall)` (`recall_count`); if contested, run `hermes factonio trail --recall --repo <repo> --query '<request>'`.
- **Pre-handoff Decision Trail audit (multi-PR and `rigor: "high"` runs):** run `hermes factonio trail --audit --workstream <w> --json`, ideally reviewed by a different vendor family; list `missing_evidence`, `weak_evidence`, `unclosed_escalation`, or `gate_loosening` findings in an **Attention** section.

## Human Handoffs (Ketchup)

When stopping for a user decision (`publish_policy: ask`, `merge_policy: ask`, `inconclusive`, escalations): 1. **Plain language first**; 2. **Visuals before prose**; 3. **Self-contained**; 4. **One recommendation**; 5. **Evidence and risk**, leading with the **Attention** list; 6. **Exact ask** (e.g. "Reply `merge` or `hold`").

## Error Handling

- **Card blocks with `needs_input`:** decide routine choices; escalate product/policy questions with a recommendation.
- **Closing or superseding a Change:** never raw `gh pr close`/`glab mr close` a Factonio Change; use `hermes factonio close-change` (or `hermes factonio archive <workstream>`) to archive its Cards too.
- **Crash pickup (reclaimed or crashed Card):** inspect runs, branch, and open PR; respawn to resume (`factonio:build` §1b) or cold-restart; never duplicate either.
