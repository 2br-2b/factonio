# Factonio Behavior Check Harness and Verdict Reference

Supporting detail for `skills/verify-behavior/SKILL.md`. The skill is the operational contract; this file holds the long-form `.factonio/` Harness rules, user-POV gotchas, prose Holdout rules, the full metadata example, and extended error handling. Load it with `skill_view(name="factonio:verify-behavior", file_path="references/harness-and-verdict-reference.md")`. The Strict Information Barrier in the skill applies unchanged to everything here.

## Panel lanes

A Card stamped `- Verification panel: \`vp_...\`` is one independent lane of a `rigor: high` multi-vendor Verification Panel. The barrier and Harness instructions apply unchanged to every lane. Do not read, wait for, or echo other lanes' Cards or Verdicts; return your own `pass`/`reject`/`inconclusive`. Any lane's `reject` or `inconclusive` blocks the panel consensus.

## Exploratory Checks only when a Mechanical Verification receipt is present (long form)

Verify runs in two stages. **Mechanical Verification** is zero-LLM: before this Card exists, the Orchestrator runs the local Harness and Formal Check on the exact `head_sha` in a detached Worktree (Mechanical Checks: Repository checks only; nothing under `holdout/` is ever executed), applies the remote CI pre-gate when `gate_verify_on_ci` requires it, and records an immutable, barrier-safe `mechanical_verify` receipt in `trail.db` (opaque `scenario-NN` Holdout counts only). **AI Verification** is this Card and the Code Check Card; they are spawned only after Mechanical Verification passed.

When the Card carries a `## Mechanical Verification Receipt` section naming a receipt `d_<id>` and the same `head_sha` you checked out:

| Already proven by Mechanical Verification (DO NOT re-run) | Still your job (Exploratory Checks) |
| --- | --- |
| Doctor commands | build and launch the artifact you drive |
| every `.factonio/` hook (`static_check`, `architecture`, `code_health`, `property_test`, `mutation`, `formal_spec`, `visual_diff`) | prose scenarios and acceptance criteria that need judgment |
| unit tests, lint, type checks, exactly as the declared hooks run them | every prose scenario, including scenarios that run tests or Repository commands with a varied environment (`PATH`, env vars), flags (`-run`, `-count`, `-shuffle`), injected faults or isolated inputs |
| | interactive and exploratory flows from the user's point of view |
| formal specs (model check, trace replay, `sync_commit` freshness) | UI/visual fidelity against approved `design/` previews |
| Read-only probes and `gate_loosening` | anything the receipt does not list as proven |

- The receipt proves the baseline only: the declared Doctor, `.factonio/` hook, read-only probe and formal-spec commands, run as declared. Every prose Holdout still runs here, including one that runs a test command under a varied environment, flags, injected faults or isolated inputs: a scenario is never `inconclusive` merely because it runs a test command. Cite the receipt id instead of re-running the baseline it proved.
- **Earned fast path:** when zero Holdouts exist and every prerequisite holds (`blackbox_mode: mechanical_only`), no Behavior Check Card is spawned at all, because the Harness already proved deterministic behavior. If you are reading this on a Card, Exploratory Checks are required.
- The receipt proves nothing when its `head_sha` differs from your checkout, when the section is absent, or when it reports anything other than a pass: run the full procedure (Mechanical Checks and Exploratory Checks).
- Report `mechanical_verify_receipt` as the `d_<id>` you relied on, or `null`.

## Isolated checkout (long form)

PR mode uses a default full clone (never `--depth`), so branches far behind base still check out (GitHub shown; on GitLab use `glab repo clone` and `glab mr checkout <iid>`):

```bash
gh repo clone <owner/repo> app
cd app && gh pr checkout <pr_number>
git rev-parse HEAD
```

Fallback when `gh pr checkout` (or `glab mr checkout`) fails (a huge Repository cloned with `--filter=blob:none`, or a pre-existing shallow clone whose PR branch is more than 50 commits behind base): fetch the PR head ref directly and detach on it, or deepen history when the build needs it:

```bash
git fetch origin pull/<pr_number>/head && git checkout --detach FETCH_HEAD
git fetch --unshallow   # only when the clone is shallow and full history is required
git rev-parse HEAD
```

Verify `git rev-parse HEAD` matches the PR's `head_sha` (a mismatch is `inconclusive`, never `pass`).

GitLab merge requests use the same full clone through `glab` (prefix `GITLAB_HOST=<host>` for a self-managed instance, as the Card's commands do), with the merge-request head ref as the fallback:

```bash
glab repo clone <group/.../repo> app
cd app && glab mr checkout <iid>
git fetch origin merge-requests/<iid>/head && git checkout --detach FETCH_HEAD   # fallback
git rev-parse HEAD
```

Submodules and Git LFS: after checkout, materialize nested content the build needs; none of these commands print diffs, so the barrier holds.

```bash
test -f .gitmodules && git submodule update --init --recursive
grep -qs 'filter=lfs' .gitattributes && git lfs pull
```

If the Repository tracks Git LFS objects but `git-lfs` is unavailable and required assets remain pointer files, list each affected scenario under `disclosed_limits` (`verified-unreachable: <surface> — git lfs pull -> <observed output>`) and return `inconclusive` (or `reject` if anything runnable failed).

Local unpublished branch mode (`publish_policy: ask`): a Card titled `[verify:behavior] <owner/repo>@<branch>` (legacy `[verify:blackbox]`) has no PR yet; it gives `repo_path`, `branch`, and `head_sha`. Skip `factonio_change_gate` and `gh pr checkout` / `glab mr checkout`, and build an isolated scratch checkout of the exact commit from the local Repository (no network, never inside the Build worker's Worktree):

```bash
git clone --no-hardlinks <repo_path> app && cd app && git checkout --detach <head_sha>
git rev-parse HEAD
```

A missing commit or a `head_sha` mismatch is `inconclusive` with the exact output, never `pass`. Run the `.factonio/` Harness and acceptance criteria as usual. The barrier is unchanged: never run `git diff`, `git log -p`, or read source files in the clone, and never push, open a PR / MR, or call `factonio_publish_change`. Report `branch` and `head_sha` (with `pr_number: null`) in metadata.

Isolated Hermes home (only when verifying Hermes Agent or a Hermes plugin): on any other Repository, skip the `HERMES_HOME` recipe and isolate state with that Repository's own temp directory, test DB, or env vars (e.g. a `mktemp -d` data dir, a throwaway database URL). For Hermes Agent or a Hermes plugin, commands such as `hermes factonio init`, `doctor`, `add`, or `harness` read and write `HERMES_HOME` and the Kanban DB, so run them from the scratch checkout only with a throwaway home (recipe in the skill) so real profiles, `kanban.db`, and `plugins/` symlinks are never mutated. Export `HERMES_HOME` in its own statement so later exports expand the new home. Never run `hermes factonio init --force-link` against a real profile from a scratch checkout; the persistent worker link guard refuses ephemeral targets for exactly this reason. Remove the temporary home during cleanup.

## `.factonio/` Harness stages

When the Card has a `## Repo Verification Harness` section (or the checkout contains `.factonio/verify.md`), run its stages in order: `Launch -> Doctor -> Drive -> Evidence -> Cleanup`.

- **Doctor:** a failing Doctor command means the environment is not ready: fix it or report `inconclusive`, never `pass`.
- **Hooks:** run every declared hook (schema v2 kinds: `static_check`, `architecture`, `code_health`, `property_test`, `mutation`, `formal_spec`, `visual_diff`, `custom`) from the checkout, or `hermes factonio harness check . --run-doctor --run-hooks --run-read-only-probes --json`. A failing required hook is a `reject`; a failing or unrunnable optional hook goes under `disclosed_limits`.
- **Live Harness pass classification** (`harness check ... --run-read-only-probes --json` plus `harness audit . --json`):
  - a required hook that runs and fails is a product failure (`reject`);
  - a gate that cannot run (Doctor failure, hook timeout, command not found) is a Harness gap: fix the environment or report `inconclusive`;
  - `gate_loosening` findings (required hooks removed or downgraded to optional, Doctor commands dropped) mean the PR weakened its own gates: report them as findings and never treat the loosened Harness as the bar to `pass`.

### Frozen baselines (anti-shortcut)

- Never regenerate a `visual_diff` baseline (`--update-snapshots`, `-u`, `UPDATE_SNAPSHOTS=1`) or raise a visual threshold to turn a failing visual check green. Run the hook exactly as committed; a pixel mismatch against a frozen baseline is a `reject`.
- `gate_loosening.loosened_visual_hooks` or `visual_baseline_changes` means the PR regenerated, loosened, or tampered with a frozen baseline: report it as a finding and judge against the committed baseline.
- Frozen `visual_diff` baselines must be regular tracked files, not symlinks. Committed or live symlinks matching `baseline_paths`, at a concrete prefix of `baseline_paths`, escaping the Repository, or exposing matching baseline files fail closed, while unrelated non-baseline symlinks stay clean.

### Formal specs (`formal_spec`, fail closed)

Each `formal_spec` declares `covers`, a full-SHA `sync_commit`, `bounds` and a `mutation_proof`.

| Condition | Verdict |
| --- | --- |
| stale required `formal_spec` (covered files changed after `sync_commit`) | `reject` |
| dead `covers` glob | `reject` |
| unresolved `sync_commit` | `inconclusive` |
| `formal_spec` that cannot run | `inconclusive` |
| live schema v1 manifest or `invariant` hook | Harness gap, never `pass` |

Never `pass` with these under `disclosed_limits`.

### Read-Only Probes (`read_only: true` features)

`--run-read-only-probes` runs each read-only command twice. A git status, index or file mutation, a failure, or diverging output means a query has side effects: `verdict: "reject"`.

### Journey contracts (`journey_perf`)

The Card lists each journey contract in force. Where the probe is reachable from your checkout, re-run it and evaluate the evidence yourself with `hermes factonio harness journeys . --evidence <file> --json` (Factonio computes the statistic from raw samples; never trust a number the probe prints). A `failed` journey is `reject`; `within_ceiling` passes but goes in `summary`; a probe you cannot run (hardware, credentials, network) goes under `disclosed_limits` with the command and output (the required `journey_perf` hook still gates it in Mechanical Verification). Never edit a contract, probe or fixture to make it pass. Under a pinned receipt its `journey_results` are the hook's result: never re-run the hook command as declared; re-run the probe only as an Exploratory Check from your own fresh state, as evidence for the fidelity review below.

**Independent fidelity review (code-blind).** A met statistic counts only if it measures the user's journey. Judge every journey from the Card's contract, the raw evidence and your own drive of the public entrypoint (never the probe source or the diff). Mechanical Verification already proved the mechanical rules (schema, stale or missing evidence, echoed fields, sample counts, loosening), so never repeat them:

| Check | Reject when |
| --- | --- |
| Real user outcome | driving the journey yourself, the `end_boundary` signal fires before the useful result a user sees (a spinner, an empty list, a 202 or a first byte), or samples report success while the surface still shows a loading state |
| Proxy vs end-to-end honesty | an `end_to_end` journey runs against a simulated provider, skips render or covers only a sub-path you can observe, `proxy_of` claims more than the run exercises, or a proxy number is presented as the end-to-end outcome |
| Realistic workload | the run you observe is not the declared workload even though echoed fields match: a cold journey on a warm process or cache, a dataset far smaller than `workload.description`, or concurrent requests that are serialized |

A fidelity failure is `reject`, described as inputs, observed and expected behavior (never probe source). Fidelity you cannot reach (no public surface, hardware, credentials or a real provider) goes under `disclosed_limits` as `journey-fidelity-unverified: <journey id> — <check> -> <command> -> <observed output>` and is stated in `summary`.

## Driving from the user's point of view (long form)

Before each scenario, establish the preconditions a real user or caller would have, and avoid the gotchas that make a probe lie:

- **Fresh state:** start from a clean checkout and isolated state (an isolated `HERMES_HOME` only for Hermes Agent or a Hermes plugin; otherwise the Repository's own temp directory, test DB, or env vars), never from state left by a previous scenario, a cached build, or your own earlier probe.
- **Real entrypoints only:** use the documented CLI, HTTP API, or UI a user would touch, with the documented flags; do not import internals or call private helpers to "reach" a behavior.
- **Observe, don't assume:** confirm exit codes, response bodies, files on disk, and rendered UI yourself. A command that prints nothing is not a pass until you check its exit code and side effects.
- **Common gotchas:** inherited env vars (proxies, plus `HERMES_HOME` and `HERMES_KANBAN_DB` when verifying Hermes Agent or a Hermes plugin), stale `PATH` entries, missing `--json`, relative paths resolved from the wrong directory, timezones/clocks, and pagination or truncation hiding later rows.

## API and Client Behavioral Probes

Apply when the Acceptance Contract or Holdouts involve APIs or client data flows. Every probe is strictly public-surface: drive only documented routes, CLI commands, and UI, and judge only observable responses. The Strict Information Barrier still holds: never read source files, `git diff`, or the PR diff to find limits or field names; take them from the Acceptance Contract, documented output, and responses.

- **Past default limits across parents:** seed data through public entrypoints so several parent entities together exceed the default page/row limit (for example `>100` child rows spread across parents), then confirm no parent or child silently disappears: either explicit pagination/truncation metadata is returned and following it yields every row, per-parent detail is complete, or the Acceptance Contract or documented output explicitly declares a bounded window size and every row within that declared size is returned. Undeclared silent truncation or dropped parents fail.
- **Summary vs. detail:** summary responses omit raw nested detail arrays and internal filesystem/storage paths, and their counts, badges, and status match the per-entity detail responses for the same state.
- **Empty, error, and unreadable-store responses:** an empty store returns a well-formed empty result; a missing store behaves as the Acceptance Contract declares (for example an empty `200` for a store created lazily on first write, or a declared error); invalid input and an unreadable or corrupt store fail closed with the consistent error envelope and an appropriate HTTP status, never leaked internals or a fake empty success. In the client, a transient refresh failure keeps the existing cached content visible and surfaces the error.
- **Repeated and concurrent mutations:** for mutations that declare idempotency (such as an `Idempotency-Key`), repeat the same mutation and fire concurrent duplicates and confirm the observable effect happens once; for mutations that declare single-flight semantics, fire overlapping concurrent requests and confirm one in-flight effect, judging sequential repeats after completion against the declared Acceptance Contract rather than requiring a single effect. In the client, confirm the single-flight/double-submit guard survives a background refresh or late detail arrival.
- **Scale, cache grain, and bootstrap:** seed a realistic multi-parent growing history through public entrypoints. After one unrelated write, other cached reads stay warm (unchanged and fast) while a write an entity reads shows on its next read; N concurrent reads right after an invalidation finish in ~1x one read, not Nx, with identical results and no stampede; with the global status/bootstrap aggregate slow or pending, scoped views still render their content.
- **Growing-store complexity:** grow the store across many unrelated entities while holding one scope fixed; that scope's read latency tracks its own rows, not the total entity count (a lookup indexed by scope key, never a per-row scan over another growing collection). Seed many duplicate rows: latency tracks distinct rows, proving deduplication before expensive per-row transforms.
- **Shared-read failures are never cached:** make the store transiently unreadable while concurrent reads wait on one shared computation; every waiting caller gets the error (none a fake success). After recovery, the next read recomputes and succeeds rather than replaying the cached error.
- **Backward-compatible client fallback (when declared):** with the newer endpoint unavailable (`404`/`405`), the client falls back per poll as documented; with `5xx` or network errors, the error is surfaced rather than masked as a fallback.

## Prose Holdouts (long form)

- Holdouts are prose `.md` scenarios (Setup, Action, Expected result, Failure signal). Drive each through the documented CLI, HTTP API, or UI exactly as described, from the checkout.
- Never execute any file from the Card's `holdout/` directory. A stray `.py` / `.js` / `.mjs` / `.cjs` / `.sh` file there is a Define defect: read it as prose if it describes a scenario, never run it, and note it under `disclosed_limits`.
- Findings summarize only the observable behavioral failure (input, observed vs expected behavior); never paste scenario text, file names, or paths.
- Probe sensitivity: for `rigor: high` lanes (and any acceptance command with a fault mode), `hermes factonio harness prove-sensitivity <checkout> --cmd "<positive>" --negative-cmd "<faulted>" --json` must report `sensitive: true` first. A `vacuous` probe (fault still exits `0`) or an `unrunnable` probe (`126`/`127`/timeout) proves nothing: never count it green or pad it with assertions; report it `inconclusive` and flag it for removal.

## Mechanical Checks / Exploratory Checks (`## Behavior Check Execution`)

- Mechanical Checks (Repository Harness Drive/hooks and acceptance commands) always run: in Mechanical Verification when a receipt is pinned to `head_sha`, otherwise on this Card.
- `Exploratory Checks ...: skipped`: zero Holdouts exist and no escalation boundary was touched, so Exploratory Checks may be skipped; say so under `disclosed_limits`.
- `Exploratory Checks ...: required` (or no section): run every scenario.
- A Mechanical Checks failure is a `reject` either way.

## Verdict detail

- `pass`: only when every acceptance criterion and hidden scenario was actually executed and succeeded, except a declared Merge Gate criterion, which is deferred, never executed (see Merge Gate criteria below). Optional environment checks you could not reach may still be listed under `disclosed_limits`, but a skipped **required** scenario means the Verdict is not `pass`.
- `reject`: any scenario fails, crashes, or disagrees with expected observable behavior. A failure outranks unrunnable scenarios. Describe failures purely in terms of inputs, observed behavior, and expected behavior; never quote hidden scenario filenames or scenario text if it would let a Build worker hardcode answers; summarize the failing behavioral contract instead.
- `inconclusive`: required scenarios could not run. Do not round it up to `pass`, do not omit it from `summary`, and list every skipped or unrunnable surface, scenario, or check under `disclosed_limits` with the exact reason and the command or step that failed to run.
- Any Verdict with a non-empty `disclosed_limits` must mention those limits in the Card `summary`.
- `verified-unreachable`: prove with a concrete command and its observed output that a required surface or scenario cannot be reached from the user's point of view in this environment (service down, credential absent, platform unsupported, no browser), and record it as `verified-unreachable: <scenario or surface> — <command> -> <observed output>`. A `verified-unreachable` required scenario makes the Verdict `inconclusive`, never `pass`. It is outranked by `reject`: if any runnable scenario failed, the Verdict is `reject` and the `verified-unreachable` entries stay listed under `disclosed_limits`. "I did not try" is not `verified-unreachable`; run the probe first.
- Owner-only surfaces: some commands intentionally refuse every Kanban worker context, Behavior Check included (`hermes factonio harness approve`, `hermes factonio cache prune`, `hermes factonio countersign`, or any admin-only gate exiting 1 with an `owner-only` error). Never bypass such a guard: do not strip or rewrite the worker environment, redirect `HERMES_HOME` to dodge it, spawn the command outside your process tree, or patch the guard. Verify the guard and every worker-reachable / read-only surface instead: the worker-context refusal (exit code, `owner-only` error, zero mutations to the state it would have changed) and the read-only or validate-only commands around it. When the Acceptance Contract or scenario only requires that refusal (owner-side execution being covered by Mechanical Verification / CI owner-context CLI tests and Code Check), the confirmed refusal is a passing check, not `verified-unreachable`. When a scenario explicitly requires running the owner-only command itself, record `verified-unreachable: <scenario> — <command> -> <owner-only refusal>` and the Verdict is `inconclusive` (outranked by `reject`); never fabricate its result.
- `pre-existing-scenario-mismatch`: applies only to a failure caused by an incidental, out-of-scope scenario precondition or CLI-formatting assumption, e.g. pre-existing log noise on stdout or default formatting that fails even on a clean, unrelated input on base (`ktlint --stdin -F` printing `INFO` logs for a clean `fun foo() {}`). When such a prose scenario fails on head, run a baseline control before choosing `reject`: a separate scratch checkout of the unmodified base commit (the PR base, or `git merge-base <head_sha> <base ref>`), rebuilt and run with the identical command and assertion. Never use `git diff` to decide. If base fails identically on that incidental assumption, the scenario (not the Change) is wrong: record `pre-existing-scenario-mismatch: <scenario/surface> — <command> -> base: <observed>; head: <observed>` under `disclosed_limits`; the Verdict is `inconclusive`, never `pass`. It never covers the Change's own target bug, new feature, or required edge-case behavior: a scenario exercising target behavior that fails on head is `reject` even when base fails identically (the bug was not fixed or the feature not implemented). It is outranked by `reject`: a scenario that fails only on head, or fails differently on head than on base, is a head regression (`reject`). Mechanical Checks / required hooks and acceptance criteria are never downgraded to `inconclusive` by this rule; their failures stay `reject`.

## Merge Gate criteria (deferred, never executed)

A criterion under `### Merge Gate criteria` in the Acceptance Contract needs a published Change (forge CI or review state). Local Verify runs before publication, and the land gate enforces the criterion on the published Change, so judging it here would only ever produce a false `inconclusive`.

- Never execute or judge a declared Merge Gate criterion, and never list it as `verified-unreachable` or under `disclosed_limits` (except a named-check criterion, below).
- Record each one in `deferred_criteria` as `{"kind": <kind>, "criterion": <the criterion text>}`. `kind` is the declared `forge_checks` or `forge_review`; the object has exactly these two keys and a non-empty `criterion`. A malformed entry or unknown kind makes every land path refuse.
- A `forge_checks` deferral covers only the aggregate (at least one SUCCESS, none failed or pending), never a specific named check or workflow.
- **Named-check criterion** (a specific check or workflow must succeed, e.g. `ci.yml` on the PR head), declared under `### Merge Gate criteria` or not: never return `pass` around it. When every other criterion passed, return `inconclusive` with `inconclusive_cause: "deferred_criteria"`, the criterion in `deferred_criteria` as `{"kind": "forge_checks", "criterion": <the criterion text>}`, and `named forge check: <criterion> - aggregate forge_checks only; named-check enforcement belongs to branch protection` under `disclosed_limits` (example below). A `reject` outranks it; any other unrunnable surface makes it a plain `inconclusive` without `inconclusive_cause`. It overrides the `pass` rule below.
- Return `pass` when everything else passes. Any failure is still `reject`, and any other unrunnable required surface is still `inconclusive`.
- **Undeclared criterion needing publication:** when an acceptance criterion is not under `### Merge Gate criteria` but needs a published Change (a forge CI run or review on the PR head), and every other criterion passed, return `inconclusive` with `inconclusive_cause: "deferred_criteria"` and that criterion in `deferred_criteria` under the matching kind. Never set `inconclusive_cause` when anything else is unrunnable or failed. The Orchestrator then declares it and re-verifies the same SHA, and a later `pass` that defers the same kinds supersedes this card.

Deferring `pass` (completion `metadata`):

```json
{
  "phase": "verify-behavior",
  "verdict": "pass",
  "repo": "owner/repo",
  "pr_number": null,
  "branch": "feature/contracts-ci",
  "head_sha": "<40-char commit sha>",
  "scenarios_run": 4,
  "scenarios_passed": 4,
  "mechanical_verify_receipt": "d_<id>",
  "deferred_criteria": [
    {"kind": "forge_checks", "criterion": "Forge CI at the PR head: at least one check concludes SUCCESS and none failed or pending"}
  ],
  "disclosed_limits": [],
  "findings": [],
  "coverage": {"checked": ["4 prose verification scenarios and the acceptance commands on the head"], "unchecked": []},
  "prior_findings": []
}
```

Deferral-only `inconclusive` (completion `metadata`):

```json
{
  "phase": "verify-behavior",
  "verdict": "inconclusive",
  "inconclusive_cause": "deferred_criteria",
  "repo": "owner/repo",
  "pr_number": null,
  "branch": "feature/contracts-ci",
  "head_sha": "<40-char commit sha>",
  "scenarios_run": 4,
  "scenarios_passed": 4,
  "mechanical_verify_receipt": "d_<id>",
  "deferred_criteria": [
    {"kind": "forge_checks", "criterion": "Forge CI at the PR head: at least one check concludes SUCCESS and none failed or pending"}
  ],
  "disclosed_limits": [
    "undeclared Merge Gate criterion: forge CI at the PR head needs a published Change; declare it under ### Merge Gate criteria and re-verify."
  ],
  "findings": [
    {"rule": "forge CI at the PR head passes", "kind": "verification", "severity": "non-blocking",
     "input": "the unpublished local branch", "observed": "no forge CI run exists before publication", "expected": "a CI result on the PR head"}
  ],
  "coverage": {"checked": ["4 prose verification scenarios and the acceptance commands on the head"], "unchecked": ["forge CI at the PR head"]},
  "prior_findings": []
}
```

## Named-check criteria (deferral-only `inconclusive`)

The aggregate deferral the land gate enforces is recorded, and the named check is disclosed for branch protection. After the Orchestrator amends the contract, a later `pass` deferring `forge_checks` at the same SHA supersedes this card. Completion `metadata`:

```json
{
  "phase": "verify-behavior",
  "verdict": "inconclusive",
  "inconclusive_cause": "deferred_criteria",
  "repo": "owner/repo",
  "pr_number": null,
  "branch": "feature/contracts-ci",
  "head_sha": "<40-char commit sha>",
  "scenarios_run": 4,
  "scenarios_passed": 4,
  "mechanical_verify_receipt": "d_<id>",
  "deferred_criteria": [
    {"kind": "forge_checks", "criterion": "The ci.yml workflow on the PR head concludes success"}
  ],
  "disclosed_limits": [
    "named forge check: The ci.yml workflow on the PR head concludes success - aggregate forge_checks only; named-check enforcement belongs to branch protection"
  ],
  "findings": [
    {"rule": "the named CI workflow succeeds on the PR head", "kind": "verification", "severity": "non-blocking",
     "input": "the unpublished local branch", "observed": "no forge CI run exists before publication", "expected": "that workflow concludes success"}
  ],
  "coverage": {"checked": ["4 prose verification scenarios and the acceptance commands on the head"], "unchecked": ["the named CI workflow"]},
  "prior_findings": []
}
```

## Finding kinds

- `code`: the Change breaks a promised rule (it needs a Build fix).
- `scenario`: a scenario cannot run as written, or its expectation fails identically on base and head (`pre-existing-scenario-mismatch`).
- `verification`: the environment, Harness or credentials, or a measurement taken on a loaded host, kept the check from proving anything (`verified-unreachable`).

Every finding states `input`, `observed` and `expected` as observable symptoms only, never scenario text or file names. Unchecked areas go in `coverage.unchecked`, never in `findings`.

## Full metadata example

```json
{
  "phase": "verify-behavior",
  "verdict": "inconclusive",
  "repo": "owner/repo",
  "pr_number": 42,
  "head_sha": "<40-char commit sha>",
  "scenarios_run": 3,
  "scenarios_passed": 3,
  "mechanical_verify_receipt": null,
  "disclosed_limits": [
    "verified-unreachable: payment webhook scenario — `curl -X POST .../webhook` -> 401 (STRIPE_TEST_KEY unavailable in worker environment).",
    "pre-existing-scenario-mismatch: clean stdout on format — `ktlint --stdin -F < Foo.kt` -> base: INFO log lines on stdout; head: INFO log lines on stdout."
  ],
  "findings": [
    {"rule": "payment webhooks are accepted", "kind": "verification", "severity": "non-blocking",
     "input": "POST .../webhook", "observed": "401: STRIPE_TEST_KEY unavailable in the worker", "expected": "the webhook is processed"},
    {"rule": "formatting prints a clean stdout", "kind": "scenario", "severity": "non-blocking",
     "input": "ktlint --stdin -F < Foo.kt", "observed": "INFO log lines on stdout, identically on base and head", "expected": "no output on stdout"}
  ],
  "coverage": {"checked": ["3 prose verification scenarios"], "unchecked": ["payment webhook scenario"]},
  "prior_findings": []
}
```

### Barrier-clean completion summaries

The Dashboard/API scrub any string naming a restricted scenario path or term to `[redacted]` as a whole, so the Verdict `summary` would read as `[redacted]`. In Factonio worker context, the `pre_tool_call` hook blocks `kanban_complete` when its `summary` or `result` string mentions restricted scenario terms; rephrase and retry.

- Use neutral wording: "all 4 hidden verification scenarios passed" or "prose verification scenarios", with zero scenario paths or names.
- Keep follow-up or reconciliation Card titles barrier-clean the same way.
- Integer counts such as `scenarios_run` and `scenarios_passed` stay in `metadata`.

## Error handling (long form)

- **Build or startup fails:** return `verdict: "reject"` with the exact failing build/startup command and stderr output.
- **No hidden scenarios exist (e.g., quick task):** execute the acceptance criteria and Repository smoke/integration tests against the checked-out PR commit, then record `scenarios_run` accurately.
- **Missing external credentials or unreachable deployment:** list each affected scenario under `disclosed_limits` and return `verdict: "inconclusive"` (or `reject` if anything runnable failed); block with `needs_input` only if zero meaningful Verify could run.
