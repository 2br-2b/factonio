# Pipeline: Phases, Verify and the Merge Gate

Scope: how a [Workstream](https://factonio.omnim.ai/docs/reference/glossary/#term-workstream) moves through Factonio's four Phases, two-stage Verify, bounded Retries, local-first publishing and the Merge Gate.

**[← README](../README.md)** · [Configuration](configuration.md) · [CLI, tools and API](cli-and-tools.md) · [Compatibility](compatibility.md)

Workers run on a headless `factonio` profile. An [Information Barrier](https://factonio.omnim.ai/docs/reference/glossary/#term-information-barrier) during Verify stops confirmation bias and test overfitting.

![Factonio pipeline: Define, optional Design, parallel Build, isolated Code Check and Behavior Check behind an Information Barrier, then the exact-HEAD Merge Gate](images/architecture.svg)

Canonical domain terms and pipeline boundaries are enforced in `vocabulary.py` and `tests/test_architecture_invariants.py`.

## The four Phases

Each Workstream runs Define, an optional Design, Build and Verify. The [Manual](https://factonio.omnim.ai/docs/learn/how-factonio-works/#the-four-phases) explains each Phase, Specification, Acceptance Contract, Holdout, Unit, Card and Change.

1. **Define (`factonio:define`)** writes the **Specification** `spec.md` (criteria, plan, Unit DAG), the public **Acceptance Contract** `acceptance.md` and hidden prose **Holdouts** in `holdout/`.
2. **Design, optional (`factonio:design`)** runs for UI (`has_ui: true` or on request). `design_provider: hermes` (default) builds HTML/CSS previews, `claude-design` uses the `claude` CLI, `design_provider: off` skips it.
   - `design_approval: ask` (default) waits for you before Build, `design_approval: auto` does not.
   - Design delivers the smallest design you can approve and Build can implement without guessing: a binding `DESIGN.md`, self-contained HTML previews and rendered screenshots, scaled to the change.
3. **Build, parallel (`factonio:build`)** runs each Unit as a `[build]` Card in its own Worktree. It reads `spec.md` and approved `design/`, never `holdout/`, and opens a Change (PR or MR).
4. **Verify, isolated (`factonio:verify-code` + `factonio:verify-behavior`)** has two stages.
   - **Mechanical Verification (zero-LLM)** runs the [Harness](https://factonio.omnim.ai/docs/reference/glossary/#term-harness) (Doctor, required hooks, read-only probes, Gate Loosening checks) and **Formal Check** on the exact `head_sha` in a throwaway worktree, never the prose Holdouts.
   - `gate_verify_on_ci` sets a CI pre-gate: `auto` waits for green CI only before `rigor: high` Verification Panels (multi-vendor check pairs), `always` before every AI check, `never` never. The **Merge Gate** still enforces CI.
   - Its `head_sha`-pinned `mechanical_verify` receipt goes to the Decision Trail (the decision log). A failed or pending one spawns no AI check.
   - A passing receipt earns the fast path: Behavior Check is skipped only when zero Holdouts exist.
   - **AI Verification** runs two isolated checks in parallel that skip what Mechanical Verification proved.
     - **Code Check** (`[verify:code]`) reads `spec.md` and `git diff`, never `holdout/`. It judges Specification fidelity, semantics, blast radius and gate integrity (`.factonio/formal/` too), not tests.
     - **Behavior Check** (`[verify:behavior]`) runs the artifact against the Acceptance Contract and `holdout/`, never source or diffs, for prose, interactive, exploratory and UI checks.

## Retries and the Merge Gate

A rejected **Verdict** starts a bounded Retry, and a Change lands only at its exact verified head. The [Manual](https://factonio.omnim.ai/docs/learn/retries-panels-stacking-and-trail/#the-exact-head-merge-gate) explains both.

- Retries stop at `max_retries` and report only observable symptoms. Each Retry Build Card carries the generated findings ledger.
- Open `scenario` or `verification` findings never get a Build Retry. They go to a scenario fix (a Define amendment) or a verification fix. When a later Verdict reports one `open` again, Verify is refused until a `verification_fix` decision records the fix for that exact recurrence.
- At the limit no Build is created. One read-only `[assess]` Card decides exactly one outcome (`complete_fix`, `different_approach`, `spec_conflict` or `verification_problem`) with a recommendation, the orchestrator asks the owner once, and only the owner's recorded `retry_limit_decision` (`hermes factonio retry-decision`) lets Builds continue. Nothing proceeds on silence.
- Forge CI (none for `local`), both checks and every required [specialist reviewer](configuration.md#required-specialist-review-at-publication-and-landing) must pass on the **exact live `head_sha`** (a failing required reviewer only through its own [owner countersign](configuration.md#owner-countersign-of-failing-specialist-reviewers), never a built-in one). The Change then lands with `merge_method` (default `squash`) under `merge_policy: auto`, or waits under the default `merge_policy: ask`.
- `factonio_change_gate` / `hermes factonio change-gate` read a Change's live HEAD SHA, mergeability, reviews and CI. `--stack` / `stack_change_ids` gate a stack bottom-to-top.
- `factonio_land_change` / `hermes factonio land-change` land only at the verified HEAD SHA (see the [CLI reference](cli-and-tools.md#cli-subcommands-hermes-factonio-)).
- **Forge:** with your `gh auth` / `glab auth` token Factonio reads metadata, CI and issues, and pushes, opens, closes and merges PRs / MRs per `publish_policy` and `merge_policy`. `local` only merges verified branches into its default branch.
- Both policies default to `ask`. A `pre_tool_call` hook blocks `factonio_land_change` / `factonio_publish_change` in the `factonio` worker profile and unattended, YOLO or approvals-off sessions.
- Elsewhere it asks you to approve the exact call (`head_sha` included). Only approval, never a denial or timeout, authorizes it.
- Keep forge branch protection on.
- **Stacked Changes:** a Build Card can stack on a parent Change (`base_branch` / `stack_parent_change_id`). After the parent lands, `factonio_restack_change` / `hermes factonio restack-change` rebase the children in a throwaway Worktree and report `git patch-id` Verdict continuity.

## Needs you: blocking items only

`GET /v2/inbox` puts every item in one `lane`, and only `needs_you` items count toward `Needs you`. The [Manual](https://factonio.omnim.ai/docs/guides/desktop-ui/#needs-you-blocking-items-only) explains the lanes.

- It feeds the inbox `need_you_count` and preview, `/status.attention`, each Workstream's `needs_you_count`, `needs` and status, and each Unit's `need`.
- Others keep their actions, in `handled` (a Build Retry runs) or `maintenance` (`maintenance_count`, with a `lane_reason`).
- A rejected Change needs a countersign only while its stored gate snapshot says `open` (an unlanded local branch counts) and no Build Retry runs.
- A failed forge read keeps the stored state. A merged, closed or unread Change is `maintenance`.
- `POST /v2/refresh {}` re-checks, in the background, each countersign Change whose snapshot is missing or due.
- An unapproved Harness needs you only while an active Workstream (a running, ready, todo, blocked or triage Card) uses it.
- Every item of a closed Workstream is `maintenance`.
- Each item serves an `intervention`: a worker `decision` with its options, a guard `blocker` (nobody waits for a reply), a `gate`, or a `message` when no request is bound to the current block. Its `responses[]` are drafts only: nothing is sent or changed until you send one.
- **Refused Define handoff:** a Define Card carrying the `factonio:define` skill gets its `kanban_complete` refused, naming each failed check, until its declared outputs pass. The Card stays `running` meanwhile. The [Manual](https://factonio.omnim.ai/docs/learn/safety-gates-and-threat-model/#the-handoff-gate) explains the gate.
  - `spec_missing`, `spec_task_dag_missing`, `spec_references_hidden_scenarios`: `spec.md` with a `## Task DAG` Unit line naming no hidden scenario path or file.
  - `acceptance_missing`: a non-empty `acceptance.md`.
  - `use_cases_missing`: `spec.md` and `acceptance.md` each need a plain-text `## Goals and acceptance criteria` holding a `### Use cases` heading (level 3 to 6). At least one unindented one-line entry `- Starting state: ... Action: ... Expected: ...` must follow it, each label once, in that case and order, each value with a letter or digit. Other lines are ignored. From the top of the file to the end of that section, no code fence, `<` or `&` is allowed. Headings are those the CommonMark parser markdown-it-py reports, and only the first Goals section counts. The line names the file and the expected shape.
  - `use_cases_unverifiable`: markdown-it-py cannot be imported, so the use cases cannot be checked. The line names the missing module.
  - `scenarios_missing`, `scenarios_not_prose`: one or more non-empty prose `.md` scenarios and nothing else.
  - `report_missing`: `investigate` needs only the report.
  - `outputs_undeclared`: the Card header is malformed. Restart the Workstream.
  - Arena Cards (competing Define or Design candidates) and Cards titled `[define]` without the skill are exempt.
- **`role_drift` block:** a Define Card's tool calls except `kanban_block` are refused while its workspace, or a checkout within three levels of `<HERMES_HOME>/cache/scratch/<card id>`, has a modified or staged tracked file (`git status --porcelain --untracked-files=no`). Keep what you want on a Build branch, restore the listed checkout (`git restore --staged --worktree --recurse-submodules .`) and unblock. The [Manual](https://factonio.omnim.ai/docs/learn/safety-gates-and-threat-model/#the-role-drift-guard) explains the guard.
  - The worker blocks the Card `needs_input`, reason `role_drift:` plus each checkout and file. The first hit writes one reserved `role_drift` Trail row.
  - The guard reverts nothing. The restore resets listed submodules too, and the next call re-checks.
  - Its Needs you card reads the report as is until you press `Check again` (see [intervention cards](#needs-you-intervention-cards)).
  - A workspace with no `.git` entry is walked like scratch: each checkout within three levels counts.
  - A copy also blocks: a directory in that walk with no `.git` entry that holds every root file of a registered Repository with four or more. Keep what you want from it, delete it or move it out, and unblock.
  - A registered path that exists but is no git checkout fails closed for every Define Card. Repair it or run `hermes factonio remove <slug>`.
  - Never delete the workspace (scratch checkouts are fine): a missing workspace or a failing `git status` fails closed.
  - Untracked files, new commits and a moved `HEAD` never count. `role_drift guard failed closed`: git or the Card read failed, fix it.
  - A worker ending its turn without `kanban_block` is respawned and refused. Three in a row park the Card `blocked` (sticky) with a `protocol_violation` error.
  - The `role_drift` row carries the worker's run id, so the block that follows is served as a guard `blocker`.
- **`kanban_block` handoff check:** on a Card carrying a `factonio:*` skill, a worker's `kanban_block` with kind `needs_input` is refused, with instructions, until `factonio_request_intervention` recorded a request in the same run. It refuses at most twice per worker process (overlapping checks run one at a time, so the count and numbering stay exact), then the block proceeds. Hermes tells overlapping hook calls apart by their `tool_call_id`. Calls sent without one are one call to Hermes, and Hermes refuses the overlapping ones itself (`timed out or is still running`) before Factonio sees them. It never refuses other kinds, a run without `HERMES_KANBAN_RUN_ID`, a process whose calls the `role_drift` guard refused, or when its own read fails.

## Needs you: intervention cards

A blocked Card brings you a decision, not a log to read. Each inbox item renders as one intervention card in the Work tab, the Inspector and the sidebar `Needs you` stack. The card shows the fields the item serves in `intervention` and never reads the worker's prose for meaning.

- **Brief:** the headline, why it matters, who can act, the worker's recommendation, then each option with its consequence, all in full at any width. `N comments since this was raised` counts comments by anyone but the assignee since the block (`replies_since`). A Card in `triage` reads `Parked after N blocks` (`parked`).
- **Request:** a worker calls `factonio_request_intervention` before its `needs_input` `kanban_block` (the handoff check above). The request binds only to that run's block, so an answered question shows under `Earlier on this card`, never as the current one.
- **Drafts only place text:** each response button shows its served `label`, and its served `effect` shows before you press it. A press puts the served `draft`, which names the Card (and the option of a decision), in the chat composer, or on the clipboard when no composer is open. Nothing is sent, unblocked or resumed until you send the draft yourself.
- **Re-check:** a `role_drift` blocker first reads `Reported (age). Not checked since.` `Check again` (`POST /v2/inbox/{item_id}/recheck`) reads `git status` in the reported registered checkout and records one `blocker_recheck` Trail row. The card then reads `Still present` with the files modified now, `Cleared` with `Draft resume request`, or `The checkout could not be read`. It changes nothing in the checkout.
- **Missing context:** a notice names what is missing for a block with no bound request (`legacy`), a request that cannot be served (`unavailable`: `invalid_request`, `unsupported_schema` or `withheld`) or an older backend's item. The worker message as served and one generic `Draft a reply` follow.
- **Details on demand:** an opened sidebar item, the selected Work item and the Inspector read `GET /v2/inbox/{item_id}` for the whole worker message, comments, what the worker tried and earlier blocks. A closed sidebar item reads nothing.

## Local-first publishing (`publish_policy: ask`)

With `publish_policy: ask`, nothing reaches the forge until you approve. The [Manual](https://factonio.omnim.ai/docs/guides/local-git/#local-first-verification-with-publish_policy-ask) walks through it.

- `publish_policy` and `merge_policy` default to `ask` (globals `default_publish_policy` / `default_merge_policy`). A stored `auto` stays.
- `publish_policy: auto`: Build pushes its branch and opens the Change.
- `publish_policy: ask`: Build only commits locally (no `git push`, `gh pr create` or `glab mr create`). Both checks (and `rigor="high"` panels) verify that `head_sha`.
- On approval, `factonio_publish_change` (`hermes factonio publish-change`) publishes that SHA. Forge CI, the **Merge Gate** and `merge_policy` take over.
- `local` never publishes: `factonio_land_change` (`hermes factonio land-change`) lands verified branches on its default branch.
- A criterion that needs a published Change (forge CI or review) is declared under `### Merge Gate criteria` as `forge_checks` or `forge_review`, so Behavior Check defers it in `deferred_criteria` and local Verify can still pass. Every land path then refuses until the forge reports that evidence at the exact head.

## Verification Panels (`rigor: high`)

A high-Rigor Verify runs one isolated check pair per model of a multi-vendor `verify_panel`. The [Manual](https://factonio.omnim.ai/docs/learn/retries-panels-stacking-and-trail/#verification-panels) explains the consensus.

- `rigor: "high"` applies per call or via `default_rigor: high`, failing closed below 2 vendor families.
- `gate_verify_on_ci: auto` waits for green CI.
- `factonio_evaluate_panel` (or `hermes factonio panel`) folds the lanes into a fail-closed `pass` / `reject` / `inconclusive` / `pending`, with `merge_allowed` only on unanimous `pass`.
- It adds a `disagreement_summary` and findings, and logs `verify_panel_consensus` to `trail.db`.
- One multi-vendor router can supply every lane (see [Configuration](configuration.md#phase-models)).

## Specialist reviewers

A Repository owner can add reviewers for one concern each, such as SDK compatibility or maintainability. [Configuration](configuration.md#specialist-reviewers) documents the policy, its commands and the API.

- The policy lives only in the Repository registry under the Hermes home. Only the owner writes it, never a worker, an agent tool or a checkout.
- After Mechanical Verification passes, every Verify round spawns one isolated `factonio:verify-specialist` Card per reviewer beside the built-in checks. This includes a docs-only Change, an earned fast path and `rigor: high`.
- A specialist Card reads the Code Check inputs and its own brief. It never reads `holdout/`, another reviewer's brief or other findings, and its Verdict never counts as a Code Check, Behavior Check or Panel lane.
- A `required` reviewer gates publication and landing at the exact head, base and required policy revision. A `reject` or `inconclusive` passes only through its own owner countersign (`hermes factonio countersign --specialist`).
- An `advisory` reviewer is shown and never waited for.
- The [example briefs and offline walkthrough](examples/specialist-reviewers/README.md) show an advisory duplication finding, a countersigned intentional SDK break, a docs-only review and a missing baseline.

## Arena (opt-in)

An Arena runs rival candidates for a contested Specification or Design. The [Manual](https://factonio.omnim.ai/docs/learn/retries-panels-stacking-and-trail/#the-arena) explains the judge.

- `factonio_spawn_arena` (`hermes factonio arena spawn`) spawns one Define or Design candidate per vendor family (>= 2, else it fails closed) and a judge that grafts the canonical artifact.
- `factonio_evaluate_arena` (`hermes factonio arena status`): read-only progress (`ready_for_synthesis`, `synthesized`).

## Formal backends

`formal_spec` models run on the default `quint` backend (Quint via `npx`) or opt-in `tlc`. The [Manual](https://factonio.omnim.ai/docs/learn/formal-verification/#quint-and-tlc) compares them.

- `tlc` needs an absolute `$FACTONIO_TLA2TOOLS_JAR` and `java` on `PATH`, never downloaded.
- Both stage files in a temp dir, never write the checkout and spawn argv lists only.
- A TLC replay reporting fewer distinct states than trace records is rejected.
- A `formal_spec` hook names the code it `covers`. When that code changes, advance `sync_commit` only after the model check, broken-variant proof and trace replay pass.
- An optional `covered_sha256` (covered files digest) alone decides freshness, squash-safe. `sync_commit` is then provenance.
- `hermes factonio harness verify-trace` replays a trace against its model (Quint, or TLA+ with the opt-in `backend: "tlc"`).
- A `tlc` model check is a bounded `-simulate` run by default (`mode: "simulate"`). `mode: "check"` runs exhaustive BFS (no `-simulate`, `-depth` or `-seed`), judged by TLC's exit code.
- An optional `specification` (a TLA+ identifier such as `Spec == Init /\ [][Next]_vars /\ WF_vars(Next)`) replaces `INIT` / `NEXT` in the `.cfg`.
- `properties` (unique identifiers, `mode: "check"` only) adds one `PROPERTY` line each. `check_deadlock: false` (strict boolean, default `true`) skips the deadlock check.
- Trace replay always uses `init` / `next` with deadlock checks, so a diverging step fails.
- Options left at their defaults are omitted from the canonical config.
