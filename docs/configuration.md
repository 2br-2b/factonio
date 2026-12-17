# Configuration

Scope: phase models, Repository registration and per-Repository settings, the `.factonio/` [Harness](https://factonio.omnim.ai/docs/reference/glossary/#term-harness) (schema v4, [Stack Packs](https://factonio.omnim.ai/docs/reference/glossary/#term-stack-pack), Env Runners, Report Parsers), the worker profile and local storage.

**[← README](../README.md)** · [Pipeline](pipeline.md) · [CLI, tools and API](cli-and-tools.md) · [Compatibility](compatibility.md)

## Prerequisites and forges

Linux or macOS, `git` and one CLI per forge ([Manual](https://factonio.omnim.ai/docs/start-here/prerequisites-and-models/#git-and-forge-clis)).

- Linux or macOS. Windows only via WSL2, with Hermes home and Repositories on the Linux filesystem (e.g. under `~/`), not `/mnt/c/`.
- Native Windows is unsupported: Factonio loads only a `hermes factonio` CLI that prints this message and exits 1.
- GitHub or GitHub Enterprise: `gh` (`gh auth login`). GitLab: `glab` (`glab auth login`).
- A local Repository needs only `git`. With no registered Repository, `hermes factonio doctor` (step 2) still fails its `gh` row until a local Repository is registered or `gh` is installed.
- Optional: the `claude` CLI on `PATH`, only for interactive Claude Design (`/design`) with `design_provider: claude-design`. The default `design_provider: hermes` needs nothing more.

## Phase models

Seven Hermes Auxiliary Model slots, one per Phase or helper ([Manual](https://factonio.omnim.ai/docs/start-here/prerequisites-and-models/#the-model-slots)).

| Slot | Phase | Recommendation |
|---|---|---|
| `factonio_define` | Define | Strong reasoning/planning model |
| `factonio_design` | Design (optional) | UI/frontend-capable model |
| `factonio_build` | Build (a historical `factonio_implement` route is still read) | Fast, accurate coding model |
| `factonio_verify` | Verify (Code Check + Behavior Check) | **Different vendor family from Build** for cross-model independence (e.g. Claude vs GPT or Gemini) |
| `factonio_watchdog` | Ambiguous stall triage (optional) | Low-cost fast model |
| `factonio_summary` | Human-readable names and plain-English attention summaries (opt-in: `Off (not configured)` until set; never falls back to the profile default) | Low-cost fast model |
| `factonio_evidence` | `Draft from session` evidence drafts for flagged Ledger rows (`POST /v2/trail/evidence-draft`; opt-in: off until set, never falls back to the profile default, no per-repository override). Unset: zero model calls, drafts use only the Trail and the card. Owner-only: a worker context never calls it | Low-cost fast model |

- **Single-provider multi-vendor routers work out of the box:** with **Nous Portal (`nous`)**, **OpenRouter (`openrouter`)**, **Vertex (`vertex`)** or **Bedrock (`bedrock`)**, cross-vendor Verify and `rigor="high"` Verification Panels (multi-vendor check pairs) need no second provider.
- Pick models from different vendor families on that provider, e.g. `nous` with `anthropic/claude-...` for `factonio_build` and `nous` with `openai/gpt-...` or `google/gemini-...` for `factonio_verify`.
- Set the slots in `hermes model` → **Auxiliary Models** or Hermes Desktop **Settings → Model → Auxiliary**. `--phase build`, `verify-code` or `verify-behavior` shows one pass, and historical `implement` / `verify-diff` / `verify-blackbox` spellings are still read.

```bash
hermes factonio models
hermes factonio models --phase build
```

### Reasoning effort

A thinking effort per Phase or member ([Manual](https://factonio.omnim.ai/docs/start-here/prerequisites-and-models/#reasoning-effort)).

```yaml
auxiliary:
  factonio_design: {provider: auto, model: "", reasoning_effort: xhigh}   # model from the worker profile
  factonio_verify_panel:
    - {provider: nous, model: anthropic/claude-opus-4-6, reasoning_effort: high}
    - nous/openai/gpt-5                                                    # string members never carry effort
```

- Set on an `auxiliary.factonio_*` slot, a per-Repository `models.<key>` mapping entry, or a Panel or Arena (rival candidates, one judge) member mapping (`repos.<slug>.models.verify_panel`, `auxiliary.factonio_verify_panel`, `settings.verify_panel`, `panel_models`, `candidate_models`, `judge_model`).
- **Levels:** `none` (thinking off), `minimal`, `low`, `medium`, `high`, `xhigh`, `max`, `ultra`, normalized with `.strip().lower()`. A missing key, `null`, `""` or whitespace means unset: the Card (Kanban task) inherits the worker profile's `agent.reasoning_effort` (or the provider default).
- **Precedence (independent of the model):** `repos.<slug>.models.<key>` mapping entries in model-key order (`verify_code` / `verify_behavior` before `verify`, `build` before `implement`), then `auxiliary.factonio_<phase>` (`factonio_build` before `factonio_implement`). The first layer that sets it wins.
- A Repository model override without `reasoning_effort` (a string entry included) keeps the auxiliary effort. `models.design: {reasoning_effort: low}` overrides only the effort.
- **Invalid values fail closed:** unknown strings and non-strings (YAML `true`/`false`, numbers, lists, mappings) stop the chain with `reasoning_effort: null`, `reasoning_effort_source: invalid` and a `reasoning_effort_warning` naming the config path.
- `hermes factonio models` still exits `0`, marks the line ` [reasoning_effort: invalid]` and prints a `Warning:` line.
- A Panel or Arena member with an invalid effort is excluded as malformed (advisory naming `reasoning_effort`). Members never inherit a Phase effort.
- `hermes factonio models --json` adds `reasoning_effort`, `reasoning_effort_source` (`repo:<slug>.models.<key>`, `auxiliary.<slot>`, `unset` or `invalid`) and `reasoning_effort_warning` to each Phase, and `reasoning_effort` to each `verify_panel.entries[]`.
- The human view appends ` [reasoning_effort: <level>]` and renders members as `<label> [<vendor>; reasoning_effort: <level>]`.

## Worker profile, root config and subprocesses

What `hermes factonio init` sets up and what Factonio runs ([Manual](https://factonio.omnim.ai/docs/start-here/quick-start/#install-factonio)).

- `init` runs only explicitly, never on plugin install. It creates a separate headless `factonio` profile with `approvals.mode: off`, linked to the plugin so workers resolve every `factonio:*` skill.
- It only *recommends* the root Kanban settings `kanban.dispatch_in_gateway`, `kanban.auto_decompose` and `kanban.max_in_progress` (`kanban.dispatch_in_gateway: true`, `kanban.auto_decompose: false`). Only `--apply-config` writes them.
- Plugin settings live under `plugins.entries.factonio.settings`.
- **Subprocesses:** `git`, `gh`, `glab` (always pinned to the registered host through `GITLAB_HOST`), and `claude` only with `design_provider: claude-design`. Factonio never reads vendor credential stores such as `~/.claude/`.
- Your Repositories' own commands (from `.factonio/harness.json` and the Kanban Cards) run on the host, or as argv through `mise exec` or a `devcontainer` session container when the Harness `runtime` opts in. That needs the `mise` or `devcontainer` CLI with `docker` / `podman`.

## Registering Repositories

`hermes factonio add` registers a Repository ([Manual](https://factonio.omnim.ai/docs/cookbooks/onboard-existing-repo/#register-the-repository)).

```bash
hermes factonio add owner/repo                                      # GitHub (github.com)
hermes factonio add https://gitlab.com/group/subgroup/repo          # GitLab (gitlab.com, nested groups)
hermes factonio add group/repo --host gitlab.internal:8443 --forge gitlab   # self-managed GitLab
hermes factonio add owner/repo --host ghe.example.com --forge github        # GitHub Enterprise
hermes factonio add --local --path ~/src/app                        # local Git checkout, no remote
```

- Each Repository persists one `forge` (`github`, `gitlab` or `local`) in `repos.json`, inferred from `github.com` / `gitlab.com` URLs, a bare `owner/repo` (GitHub) and `--local` / `local/<name>` (local).
- A self-hosted URL or `--host` without `--forge` fails closed with no write.
- A `--forge local` / `--local` Repository is named `local/<name>` with a letter or digit in `<name>`. Otherwise: `a local-only repository is named 'local/<name>' with a letter or digit in <name>; got '<slug>'`.
- Every `glab` call pins `GITLAB_HOST` to the Repository's host (gitlab.com by default), so an ambient `GITLAB_HOST` never redirects it.
- A Change (the unit that lands) is a PR on GitHub, an MR on GitLab and a branch on a `local` Repository (`change_id` is the number or the branch name).

## Per-Repository settings

`hermes factonio update` (alias `edit`) changes only the passed flags ([Manual](https://factonio.omnim.ai/docs/reference/defaults/#per-repository-hermes-factonio-update)).

```bash
hermes factonio update owner/repo --merge-policy ask --max-retries 5
hermes factonio update owner/repo --publish-policy ask   # verify locally, publish PRs only on approval
hermes factonio update owner-repo --default-branch develop
hermes factonio update owner/repo --design-provider hermes --design-approval auto
hermes factonio update owner/repo --design-provider inherit   # revert to global default
hermes factonio update owner/repo --overlap-rebase-policy conflicts_only   # Merge Gate allows GitHub-MERGEABLE trunk overlap
hermes factonio update owner/repo --o11y-check on --flag-audit on   # owner-only opt-ins (default off)
hermes factonio edit owner/repo --merge-policy auto --json    # `edit` is an alias
```

- Also `factonio_update_repo` from chat, or `/factonio` (`PATCH /api/plugins/factonio/repos/<slug>`, which requires `"confirmed": true`).
- Each update appends an immutable `update_repo` row to `trail.db` with the changed fields and the actor (`human` Dashboard, `cli`, `orchestrator` agent tool).
- **Owner-only:** `merge_policy`, `publish_policy`, `generated_rebuild_command`, `gate_verify_on_ci`, `overlap_rebase_policy`, `default_rigor`, `design_approval`, `o11y_check`, `flag_audit` and `specialist_reviewers` ([written separately](#writing-the-policy-owner-only)). Agent tools (`factonio_add_repo` / `factonio_update_repo`) and CLI runs in the `factonio` worker profile refuse them, the owner CLI and `PATCH /repos/{slug}` do not.
- **Retry limits:** only `--max-retries N` / `max_retries` (an integer `>= 1`) on `add`, `update` / `edit`, `factonio_add_repo`, `factonio_update_repo` and `PATCH /repos/{slug}`, persisted as `max_retries` in `repos.json`.
- The default is the global `default_max_retries` (3) Retries (re-runs) per Unit (scoped task) after a rejected Verdict (check result), CI failure, crash or timeout.
- The retired `--max-fix-rounds` / `max_fix_rounds` input and invalid values fail closed with no write (CLI exit `2` / `1`, tool `ok: false`, HTTP `422`).
- **`overlap_rebase_policy`** (`strict` / `conflicts_only` / `inherit`): the Repository override, else the global default, else `strict`. `conflicts_only` reports trunk overlap as `overlap_allowed` only when GitHub reports the Change `MERGEABLE`.
- Conflicts, workflow rebases and unknown mergeability stay blockers, and invalid config fails closed to `strict`.
- **`generated_rebuild_command`:** the rebuild command for linguist-generated files (e.g. `bun run build:desktop`), run without a shell during restack. Set with `--generated-rebuild-command CMD`, removed with `--clear-generated-rebuild-command`.
- **`gate_verify_on_ci`** (`auto` / `always` / `never`): the CI pre-gate before AI Verification (see [Pipeline](pipeline.md#the-four-phases)). `inherit` clears the override.
- **`o11y_check` / `flag_audit`** (`off` / `on`, default `off`): owner-only opt-ins via `--o11y-check` / `--flag-audit` on `add` and `update` / `edit`, or `PATCH /repos/{slug}`. No global (`config.yaml`) level.
- An absent or invalid stored value reads as `off`. `/v2` reports them with `source` `repo`, `default` or `invalid`.
- They are not clearable: `null`, `inherit` and other values fail with HTTP `422` and no write.

## Specialist reviewers

A Repository owner can name extra reviewers, each with a stable `id` and its own brief. They are stored in the Repository registry under the Hermes home (`repos.json`, key `specialist_reviewers`), never in a checkout or branch. Read it with `hermes factonio specialists list <repo> --json`. Only the owner [writes it](#writing-the-policy-owner-only). Only an owner [specialist countersign](#owner-countersign-of-failing-specialist-reviewers) accepts a failing required result. Verify rounds spawn one Card per reviewer, and required reviewers gate publication and landing (below). Two [example briefs](examples/specialist-reviewers/README.md) come with an offline walkthrough.

Stored fields (the key is absent when there are no reviewers):

| Field | Rule |
|---|---|
| `id` | `^[a-z][a-z0-9-]{0,39}$`, unique in the list; never changes after creation |
| `name` | One line, 1 to 80 characters, no control characters; display only |
| `role` | `required` or `advisory` |
| `brief` | 1 to 8000 characters; newline and tab are the only allowed control characters; it may not reference hidden verification scenarios |
| `model` | `null` to inherit the Repository's resolved Code Check model, or `{"provider"?, "model", "reasoning_effort"?}` |

- At most 8 reviewers. Unknown fields, a duplicate `id` or any rule above makes the whole stored policy invalid. `specialists list` then reports `valid: false` with the `error` and exits `1`.
- `brief_sha256` is the SHA-256 of the brief's UTF-8 bytes.
- `required_policy_revision` is the SHA-256 of the compact, key-sorted JSON of `{"v": 1, "required": [{"id", "brief_sha256", "model"}]}`, with the required reviewers sorted by `id`. It is `null` when no reviewer is `required`. Names, advisory reviewers and the resolved model never change it.
- `policy_digest` is the SHA-256 of the compact, key-sorted JSON of the whole stored list. It only detects a concurrent edit.
- A reviewer with `model: null` reports `model.selection: inherit` and the Code Check model in `resolved_model`. A chosen model reports `chosen`.
- Specialist reviewer Cards have their own Card phase, `verify-specialist`, chosen by the `factonio:verify-specialist` skill and the `- Specialist reviewer:` header stamp, never by the Card title. They are never counted as a Code Check, Behavior Check or Verification Panel lane.

### Writing the policy (owner-only)

One registry writer (`repos.registry.write_specialist_policy`) serves both owner surfaces:

```bash
hermes factonio specialists set <repo> <id> [--name N] [--role required|advisory] [--brief TEXT | --brief-file F] \
  [--model M [--provider P] [--reasoning-effort E] | --inherit-model] [--expected-policy-digest D] --confirm
hermes factonio specialists remove <repo> <id> [--expected-policy-digest D] --confirm
```

- `set` edits the reviewer with that `id` (only the flags given change) or adds it (then `--name`, `--role` and `--brief` are needed, and the model inherits unless `--model` is given). The `id` never changes. `remove` deletes the reviewer.
- `PATCH /repos/{slug}` takes the full list as `specialist_reviewers` with `expected_specialist_policy_digest` (the `policy_digest` the edit started from) and `"confirmed": true`, and no other field. An empty list removes the key.
- A worker context, an agent tool (`factonio_update_repo` / `factonio_add_repo` refuse `specialist_reviewers`) and a worker-origin request (`403`) get an `owner-only` refusal before anything is read. `hermes factonio update` has no flag for it.
- The whole new list is validated before any write (`422` / exit `1`). A different `policy_digest` is a stale or concurrent edit: `409` (exit `1`) naming the `expected` `policy_digest`. Edits run under the registry lock, so two edits from one read land exactly once.
- Only the `specialist_reviewers` key changes. Every other Repository setting is kept. An edit that changes nothing writes nothing (`changed: false`).
- Each change appends one reserved `update_specialist_policy` Decision Trail row (actor `cli` or `human`) with `changed_reviewers[]` (`id`, `change` `added` / `edited` / `removed`, old and new `role`, `brief_sha256` and model selection), the old and new `required_policy_revision` and `policy_digest`. Brief text and names are never recorded. The result also reports `decision_id`, `changed_reviewers`, both revisions and `specialist_policy`.
- An unreadable registry or `trail.db` fails closed (`503` / exit `1`). When the trail row cannot be written, the registry is restored.
- A stored policy that is invalid can only be replaced as a whole with `PATCH /repos/{slug}`. `set` and `remove` refuse it.
- Advisory-only edits keep `required_policy_revision`, so they never stale a round. Any required change makes earlier rounds `stale` until a fresh Verify.

### Specialist Cards on every Verify round

- `hermes factonio verify` validates the stored policy before anything runs. An invalid policy exits non-zero with no receipt and no Card, also with `--mechanical-only`.
- After Mechanical Verification passes and the built-in Cards exist, every round creates one `factonio:verify-specialist` Card per reviewer, required reviewers first. This holds at `standard` and `high` rigor (once per round, never per Panel lane), on an earned fast path and for a docs-only Change. A failed or pending Mechanical Verification, or `--mechanical-only`, creates none.
- A specialist Card carries the Code Check inputs (Specification, approved design, diff command, Mechanical Verification receipt), its `- Specialist reviewer:` stamp and its own brief last, under `## Specialist Brief`. It never carries `holdout/`, the Behavior Check hint or Harness playbook, a Panel stamp, another reviewer's brief or any Card's findings.
- `model: null` runs on the Repository's resolved Code Check model (`verify_code`). A chosen model runs on that model. Bodies and models are validated before any Card exists.
- The `verify` result gains `specialists` (`policy_revision`, `reviewers[]` of `id`, `role`, `card_id`, `status` `pending` or `not_started`, and the resolved `model`) and `specialist_cards`. `spawned_cards` still lists only built-in Cards. The `spawn_verify` row gains the roster `specialists` (`schema_version`, `policy_revision`, `base_branch`, `reviewers[]` of `id`, `name`, `role`, `brief_sha256`, `model_selection`, `model`, `card_id`, `start_error`).
- A reviewer whose Card fails to start is recorded with `card_id: null` and a scrubbed `start_error` (status `not_started`). The built-in Cards and the other reviewers are unaffected.
- Every created specialist Card is subscribed for completion wakes. A failed subscription keeps the Card `pending` with its `card_id` and turns the round's `subscribed` to `false`. Recheck that Card's status instead of waiting for a wake.
- With no reviewers, the result, the `spawn_verify` row and the Cards are exactly as before: no `specialists` key.

### Required specialist review at publication and landing

One decision (`land_gate.specialist_gate`, read by `repos/specialist_gate.py`) gates `publish-change` of a verified local branch and every landing path (`land-change`, `factonio_land_change` and the dashboard), and `hermes factonio specialists status` reports it. It reads only the stored policy and the target's **newest** `spawn_verify` round. An older passing round never counts.

- `state` is `not_applicable` (no required reviewer now and none on that round), `pass` (every required reviewer passed), `countersigned` (an owner countersign covers exactly the failing required reviewers, [below](#owner-countersign-of-failing-specialist-reviewers)) or `blocked`. Only `blocked` refuses, with `check: specialist_review` and a reason naming each blocking reviewer and its next action. Advisory reviewers never delay a gate.
- The round must match the current `required_policy_revision`, the live head and the target base exactly. A round recorded with a `null` base never matches. Any change to the required set, including removing the last required reviewer, needs a fresh full Verify.
- A required reviewer is `pass`, `reject`, `inconclusive`, `pending`, `not_started`, `stale` or `missing` (no round, as for an untracked Change, or no roster entry). It is `crashed` when its Card ended without a completed run. It is `malformed` when the Card is not that reviewer's `verify-specialist` Card and stamp, or its result lacks a valid `verdict`, `reviewer_id`, `head_sha`, `reason` or `findings`. It is also `malformed` when its trusted header names another Repository, Change or branch, base, head or Workstream than the round, or when more than one round rosters it. Titles are never read.
- A gate reads the specialist review from the same round its built-in checks judged. A different newest round blocks until the rounds settle.
- `history[]` keeps each recorded round with its reviewers' Verdicts, findings and reviewed `brief_sha256`, including the deciding round once a policy edit makes it stale or removes its reviewers. A shown Verdict reports the brief digest it reviewed.
- A local-first round counts for a numbered Change only through a `published` `publish_change` row linking that branch, head and base to the Change.
- An invalid stored policy, a malformed roster or an unreadable `trail.db` or `kanban.db` blocks both gates. It is never read as "no policy".
- With no policy and no roster, both gates are exactly as before. A round with an advisory-only roster is still recorded on the gate's trail row.
- `specialists status` (JSON and text) withholds a review reason or reviewer name, reason or finding (history included) naming a host path, such as the Hermes home, as `[redacted]`, as the Dashboard API does. Ids, digests, heads and revisions are kept.

### Owner countersign of failing specialist reviewers

`hermes factonio countersign <repo> <change_id> --expected-head-sha <sha> --specialist <id>... --policy-revision <rev> --why <text> --confirm` (or `POST /countersign` with `specialist_reviewer_ids` and `policy_revision`) records one owner `countersign_specialist` Decision Trail row. It is a reserved system decision: no agent tool, `factonio_log_decision` or `POST /trail/decisions` can write or supersede it.

- Owner-only: a worker context is refused before anything is read or written.
- `change_id` is a Change number for an open Change, or a branch name for an unlanded branch (any forge, read from the registered checkout against `--base-branch` or the default branch). On a `local` forge every Change is a branch, so a digits-only name such as `123` is a branch. On GitHub or GitLab the CLI reads digits as a Change number. Over HTTP there a JSON integer is a Change and a string a branch, and a digits-only string is refused.
- A refusal exits `1` (HTTP `409`) and names the `expected` `specialist_reviewer_ids`, `policy_revision`, `head_sha` and `base_branch`.
- It is refused unless the target's newest round is fresh at the live head and base and every required reviewer completed. At least one must be `reject` or `inconclusive`, and the named ids must equal that failing set exactly. `--policy-revision` must equal the current `required_policy_revision`.
- A merged Change, a landed branch, a pending, missing, stale, crashed or malformed required reviewer and an unreadable store are refused too.
- Evidence: `schema_version`, `repo`, `forge`, `change_id` (an integer Change or a string branch), `base_branch`, `head_sha`, `policy_revision`, `round_id` and `reviewers[]` of `{id, card_id, verdict, brief_sha256}` sorted by `id`.
- It covers a review only while every one of those fields equals the target's current facts (the failing set compared as a set). A fresh Verify round, a moved head or base, a new required revision, another Card or Verdict, a revoked or superseded row each cover nothing.
- On a `local` forge the branch is the Change: its countersign covers that branch's specialist check at landing. On GitHub or GitLab a countersign of an unpublished branch covers that branch's specialist check at publication only and never covers the Change opened from it: landing needs its own countersign of the Change. It is never publish approval.
- It never covers a built-in Code Check, Behavior Check or Panel rejection, and a `countersign_rejection` never covers a specialist. `--specialist` excludes `--card` and `--panel`.
- `--revoke <decision_id>` supersedes an active specialist countersign with a `revoked` row, as for a built-in one. A countersign already cited by a merged `land_change` or published `publish_change` row cannot be revoked.
- `publish_change` and `land_change` rows record `specialist_review` and, when a countersign decided it, `specialist_countersign_decision_id`.

### Specialist reviews in the Dashboard API

The `/v2` read models serve the same decision as the gates. They never decide it again and never write.

- `GET /v2/repos` items carry `specialist_policy_summary` (`required_count`, `advisory_count`, `required_policy_revision`, `valid`). An invalid stored policy counts nothing and reads `valid: false`.
- `GET /v2/repos/{slug}` adds `specialist_policy`: the `specialists list` view (`valid`, `error`, `policy_digest`, `required_policy_revision`, `reviewers[]` with brief, digests, model selection and `resolved_model`) plus `editable` and `edit_disabled_reason` (`false` and the owner-only reason in a worker context).
- `GET /v2/workstreams/{workstream}` Units carry `specialist_review`, the `specialists status` fields of the Unit's open Change or branch, read in the same snapshot as the rest of the Workstream. A numbered Change is judged at the head and base of its newest Merge Gate snapshot while that snapshot is `ok` and fresh for the Unit's head. Otherwise its base is unknown. A branch is judged at its current round: the newest Card its own Repository stamped at a new head. A late result for an earlier head never replaces it. Another Repository's stamp of the same branch name never counts. An unknown head or base blocks as `stale`. A merged Unit keeps the review it landed on, read-only: the round, state, revision and countersign its merged `land_change` row recorded. Never the merge SHA, the current policy or a later round: that round's results stay current, so an advisory result that arrives after landing is shown. A landing that recorded none is served as `not_recorded` with no round, reviewers or history: nothing is inferred from its head, the merge SHA, the current policy or a later round. A landing whose recorded round is missing, superseded or malformed is `blocked`, with no round, reviewers or history: no other round is shown in its place. Later rounds naming the same Cards never change the landed reviewers' results. A merged Unit's specialist review serves no action and no `specialist_rejection` inbox item. It is `null` when no policy is stored and no round recorded a roster. Then nothing extra is read.
- The review carries a served `label` and `tone`: `Blocked`, `Passed`, `Countersigned`, `Not required` or (a merged Unit's unrecorded landing) `Not recorded`. Each reviewer row carries one too: `Running`, `Not started`, `No result`, `Stale`, `Crashed`, `Unreadable`, `Passed`, `Rejected` or `Inconclusive`. The `round` and each `history[]` round carry their 1-based `index`, head, base and required revision, and each `history[]` round keeps its reviewers' results as reviewed.
- `actions[]` holds `countersign_specialists` only when the server judged the review countersignable. It is pinned to `change_id`, `expected_head_sha`, the exact `specialist_reviewer_ids`, `policy_revision` and `base_branch` and posts to `POST /countersign`. It is disabled while a Build retry runs. A countersigned review serves `revoke_countersign` instead.
- `GET /v2/inbox` lists a `specialist_rejection` item (needs-you on a Change confirmed open, `handled` while a Build retry runs) with that same action. Pending, unfinished and advisory-only reviews are never items.
- `GET /status` `capabilities` includes `specialist_reviewers`. A client without it shows no editor or panel.

## Harness (schema v4)

The `.factonio/` checks Factonio runs once you approve them ([Manual](https://factonio.omnim.ai/docs/learn/harness-and-gate-loosening/#what-the-harness-is)).

- Drafted by `factonio:onboard` (`skills/onboard/`, Adopt-First) when you ask your Hermes chat session to onboard `owner/repo`.
- It inspects the Repository's own task runners (`Makefile`, `justfile`, `Taskfile.yml`), CI configs (`.github/workflows/`, `.gitlab-ci.yml`) and environment managers (`mise.toml`, `.devcontainer/`).
- It confirms `setup_steps`, required and optional hooks, `watched_files`, `cache_env`, `regenerable_dirs` and the `runtime` runner with you via `clarify`. It writes a thin schema v3 `.factonio/harness.json` + `.factonio/verify.md` wrapping those commands verbatim.
- Stack Packs (`adapters/stacks/*.yaml`) supply fallback hooks only where the Repository has none.
- `runtime` is `host` by default. Opt in to `mise` (`config_file`, `tools`) or `devcontainer` (`config_path`, `workspace_folder`) only when the Repository already uses it, and Build and Behavior Check (runs the build) Cards then carry matching wrapper instructions.

```bash
hermes factonio harness approve owner/repo
hermes factonio harness check owner/repo --run-doctor --run-hooks --json
```

- `harness init` writes v4. A v3 manifest stays supported without `toolkit` / `gap_waivers` / the schema-v4-only kinds.
- **`runtime`:** the Env Runner (`host` by default, or `mise` / `devcontainer`, see below).
- **`setup_steps`:** argv install steps with a `cwd` (e.g. `["npm", "ci"]`). Each runs with `HUSKY=0` so a `prepare` script cannot rewrite the checkout's `core.hooksPath`, and an `env HUSKY=1 ...` argv prefix overrides it.
- **`cache_env`:** tool caches redirected to `{cache_dir}/<name>`, one persistent per-repository root `<root HERMES_HOME>/plugin-data/factonio/caches/<sha256(approval key)[:16]>/` (mode `0700`), shared by setup, hooks, read-only probes and later runs.
  - Each name a matched Stack Pack declares in `slotted_cache_env` resolves to a persistent `slot-<n>` subdirectory, exclusively `flock`ed by each setup run and hook using it. These are `js_ts`'s `NPM_CONFIG_CACHE` (npm/npx unpack without locking) and `python`'s `MYPY_CACHE_DIR` (separate checkouts would overwrite each other's module entries).
  - The slot is the lowest free of 8, so sequential runs reuse `slot-0` while setup, concurrent hooks and overlapping runs never share one. When all 8 are busy, a throwaway directory.
  - Other names stay shared: their tools lock or write atomically.
  - Under `devcontainer` the root maps to `/tmp/factonio-cache-<id>` inside the session container, removed afterwards, so those caches last one session.
  - A symlinked, non-directory, foreign-owned or unwritable root (or such a component below it on a declared `cache_env` path) falls back, with one warning, to a throwaway directory for one check (or call), removed afterwards.
  - A component that turns into one mid-run fails that step closed. Nothing is ever created through it.
  - A manifest entry set to `null` (`"KEY": null`) opts out of that Stack Pack default, leaving the variable unset in setup, hooks and read-only probes.
- **`watched_files`:** gate-defining configs whose edits deserve review (CI workflows, lint / type / coverage configs).
- **`regenerable_dirs`:** build output to ignore (`dist`, `target`, `node_modules`).
- **`dep_cache`** (opt-in, absent or `null` is disabled): `{"trees"?, "max_entries"? (1-64, default 6), "max_bytes"? (1 GiB-1 TiB logical, default 20 GiB)}`.
  - Each tree `{"installer", "dir", "lockfiles", "probes"?}` names the setup step whose argv starts with `installer` and the `dir` it builds from the lockfiles. `dir` is relative to that step's `cwd`, pruned by `regenerable_dirs`, never `.venv`/`venv`/`__pypackages__`/`.tox`/`.nox`/`_build`/`deps`/`.bundle`/`vendor/bundle`.
  - Omitting `trees` uses the matched Stack Packs' defaults, never `pnpm` or a virtualenv: `npm ci`, frozen/immutable `yarn install`, frozen `bun install` -> `node_modules`, keyed also by `package.json` and `node --version` / `bun --version`.
  - `composer install` -> `vendor`, keyed also by `composer.json` and `php -r 'echo PHP_VERSION;'`. `go mod vendor` -> `vendor`, keyed by `go.sum` / `go.mod` and `go env GOVERSION`.
  - Setup refuses a git-tracked `vendor/` (`tracked_tree`) and seals only one that setup step generated. Gitignoring `vendor/` keeps it out of `git status`, a recommended repository prerequisite, not a runtime check.
  - The owner approval covers that selection, so editing `stack` alone needs re-approval. A Go repository that enabled `dep_cache` with `trees` omitted re-approves once for the `vendor` default.
  - The Go key covers only `go.mod` / `go.sum` and the Go version. A new import from an already required module, or an edited local `replace` target, can restore a stale `vendor/`, so list explicit `trees` or leave `dep_cache` off.
  - A setup run keys each tree by the approval key, the steps up to it, the lockfile contents, each probe's first stdout line, the runner, the platform and the step environment. Each `cache_env` entry counts by its template, not its resolved slot path.
  - A hit copy-on-write clones the sealed snapshot (payload modes kept, plus owner write) from `{cache_dir}/deps/` into the checkout and skips that step. A clean miss runs it and seals the result.
  - Only true copy-on-write clones: Linux `FICLONE` (e.g. btrfs, XFS with reflink) and macOS APFS `clonefile`. Anything unproven runs the step normally and records the fixed-key `dep_cache` setup receipt (`status`, `reason`, `trees`, `hydrated`, `sealed`).
  - Unproven means no reflink, another filesystem, the `devcontainer` runtime, a throwaway cache root, a tracked or existing `dir`, or a snapshot embedding the checkout path.
  - A step that changed any path outside `dir` (an empty directory included), or any git ref, index entry or git metadata, is never sealed.
  - Enabling it, adding a tree, removing a lockfile or probe, or shortening an `installer` is gate loosening.
- **Hooks** (`static_check` / `architecture` / `code_health` / `property_test` / `mutation` / `formal_spec` / `visual_diff` / `o11y_check` / `flag_audit` / `custom`), each `required` or optional, with an optional `report` (see Report Parsers).
- `o11y_check` and `flag_audit` are delivered Phase 2 kinds: ordinary command hooks with no kind-specific keys. A v3 manifest or a `verify.md`-only Harness fails with `hooks[<i>].kind '<kind>' requires a schema_version 4 harness.json`.
- **`toolkit`** (optional, v4 only, non-gating metadata): `{<stack pack id>: {"adopted"?: [...], "recommended"?: [...]}}`, keyed by the Stack Pack ids the `stack` tokens select (e.g. `python`).
- Each entry needs at least one non-empty, strictly ascending list of tool ids matching `^[a-z0-9][a-z0-9_.-]{0,63}$`, and no tool both adopted and recommended for one stack.
- **`gap_waivers`** (optional, v4 only): 1-64 `{"gap", "reason", "stack"?, "paths"?}` entries. Nothing consumes waivers to skip a gate yet.
  - `gap` is any hook kind but `custom`. `reason` is 1-500 printable characters without leading/trailing whitespace.
  - `stack` is one of the manifest's Stack Pack ids. `paths` is 1-32 unique normalized Repository-relative globs outside `.git` and `.factonio`.
  - No two entries share a (`gap`, `stack`) pair. An all-stacks waiver (no `stack`) excludes stack-scoped waivers of the same `gap`.
- `harness init --force` keeps `toolkit` and `gap_waivers` verbatim, plus each prior `stack` token that selects a Stack Pack they reference but auto-detection no longer finds. It refuses (writing nothing, `--dry-run` included) when the regenerated manifest would not validate.
- A live schema v2 manifest fails closed (`schema_version 2 is retired`) in `harness check`, `audit`, `show` and [Mechanical Verification](https://factonio.omnim.ai/docs/reference/glossary/#term-mechanical-verification) before anything runs.
- `hermes factonio harness migrate <repo>` converts a schema v2 or v3 Harness to schema v4, keeping every key verbatim. `--dry-run --json` prints the migrated manifest, `from_schema_version`, `already_current` and an `approval_reminder` (`null` when the digest is unchanged, as for v3 -> v4).
- `hermes factonio harness approve <repo>` pins the exact SHA-256 digest of the auto-executed commands, and nothing runs until the live digest matches.

### Stack Packs

Fallback hooks and cache defaults per stack ([Manual](https://factonio.omnim.ai/docs/reference/stack-support-matrix/#adopt-first-packs)).

- `cpp`, `dotnet`, `elixir`, `generic`, `go`, `js_ts`, `jvm`, `php`, `python`, `ruby`, `rust`. Each `slotted_cache_env` default gets per-process slots.
- **`js_ts`:** `NPM_CONFIG_CACHE` (slotted), `YARN_CACHE_FOLDER`, `PNPM_STORE_DIR`, `BUN_INSTALL_CACHE_DIR`, `TURBO_CACHE_DIR`, `NX_CACHE_DIRECTORY` and `COREPACK_HOME`.
- `PLAYWRIGHT_BROWSERS_PATH` is no default: redirecting it breaks hooks relying on an ambient browser install. Declare it only when a setup step runs `playwright install`.
- **`rust`:** `CARGO_TARGET_DIR` and `SCCACHE_DIR`, both shared, never slotted.
- `SCCACHE_DIR` alone does not enable `sccache`. `RUSTC`, `RUSTDOC`, `CARGO_BUILD_RUSTC`, `CARGO_BUILD_RUSTDOC` and any `*_WRAPPER`, `*_LINKER` or `*_RUNNER` key (e.g. `RUSTC_WRAPPER`) are blocked in `cache_env`.
- Set the wrapper in a committed `.cargo/config.toml` (`build.rustc-wrapper`) or an `env RUSTC_WRAPPER=sccache` argv prefix.
- **`jvm`:** `GRADLE_USER_HOME` only. No Maven default: that needs `MAVEN_OPTS` or `-Dmaven.repo.local`, which `cache_env` cannot express (`*_OPTS` names are blocked, values are `{cache_dir}` paths only), so the ambient `~/.m2` stays shared and warm.
- A default set to `null` in the manifest `cache_env` opts out. A `null` slotted name is dropped from the slotted set too.
- Each pack declares its canonical `toolkit`: `{tool, kind, hook}` entries naming the capability that fills a hook kind and its starter hook (`hook: null` is metadata only). `python`, `js_ts`, `go` and `rust` list native tools, the rest `toolkit: []`.
- A fresh `harness init` writes the manifest `toolkit` per matched stack. `adopted` is every capability configured in the Repository (canonical or not, such as `tsc`, never a `tracing_sdks` library), and `recommended` every canonical tool not adopted.
- A Repository with no matched Top-4 stack gets no `toolkit` key.
- **Architecture linters** are detected adopt-first in `profile.capabilities.architecture_linters`, `configured` only from Repository evidence. A binary merely on `PATH` is `configured: false, installed: true` and never enters `toolkit.adopted`.
  - `go-arch-lint` (`.go-arch-lint.yml` / `.yaml`), and `cargo-modules` (`cargo modules dependencies --lib --acyclic`), which has no config file, so it is only ever listed as installed.
  - `archunit` and `konsist` (JVM build dependency), and `netarchtest` (`NetArchTest.Rules`) and `archunitnet` (`TngTech.ArchUnitNET`) in a `.csproj` / `.fsproj`.
  - `deptrac` (`deptrac.yaml`, `deptrac.yml`, `depfile.yaml` or a `qossmic/deptrac`, `qossmic/deptrac-shim` or `deptrac/deptrac` Composer dependency) and `phpat` (`phpat/phpat` Composer dependency).
  - `packwerk` (`packwerk.yml` or the Gemfile) and `boundary` (`:boundary` in `mix.exs`).
- Only dedicated-CLI linters get a hook, always `optional` and only once configured, so an unconfigured Repository never gets a failing one.
  - `architecture-php` (`vendor/bin/deptrac analyse`, rules in `deptrac.yaml`) and `architecture-ruby` (`bundle exec packwerk check`, `packwerk.yml`).
  - `architecture-elixir` (`mix compile --warnings-as-errors`, `boundary` rules in `mix.exs`), and `architecture-go-arch-lint` (`go-arch-lint check`, `.go-arch-lint.yml`) beside an unchanged `architecture-go`.
- `archunit`, `konsist`, `netarchtest` and `archunitnet` run inside the `tests` hooks and `phpat` inside the PHPStan `static_check` hook. With no `architecture` hook, a configured one makes `gap_report` count those hooks toward `architecture` (`gated` from required, `optional_only` from optional).
- Non-Top-4 packs keep `toolkit: []` and scaffold an adopt-first optional `tests-<stack>` hook (`kind: custom`) running the configured test runner, else the pack fallback.
  - `tests-jvm` (Maven Surefire `mvn -B test`, else the Gradle `test` task), `tests-dotnet` (`dotnet test` with `Microsoft.NET.Test.Sdk`) and `tests-php` (`vendor/bin/phpunit`).
  - `tests-ruby` (`bundle exec rspec`, else Minitest `bundle exec rake test`), `tests-elixir` (`mix test`) and `tests-cpp` (`ctest --test-dir build --output-on-failure`).
- A `junit`, `lcov`, `coverage_py`, `cobertura` or `jacoco` report also counts a hook toward `tests`.
- To gate JUnit, add `JunitXml.TestLogger` (`dotnet test --logger junit`), `rspec_junit_formatter` (Ruby) or `junit_formatter` (ExUnit). Surefire and PHPUnit (`--log-junit`) write JUnit natively.

### Stack starter templates (Top-4)

Optional starter hooks for Python, JS/TS, Go and Rust ([Manual](https://factonio.omnim.ai/docs/reference/stack-support-matrix/#starter-hooks-per-stack)).

- Configs and helpers are flat files under `.factonio/`, copied byte-for-byte from `src/factonio/harness/templates/`, never over an existing file without `--force`.
- A stack's own `code_health` hook drops the generic jscpd `code-health` hook.
- Report gating deletes the report, so each tests starter copies its coverage, and the code-health starter fails when that copy is missing.
- **Python:** `lint-python` (ruff [SARIF](https://factonio.omnim.ai/docs/reference/glossary/#term-sarif)) and `typecheck-python` (`uvx mypy .`, or `uvx mypy` when mypy is configured).
- `tests-python` (exclusive) runs pytest under coverage.py into `build/factonio/junit.xml` and the gated `coverage.json` report, copied to `build/factonio/coverage-python.json`.
- `code-health-python` joins ruff `C901` complexity with that copy in `.factonio/crap_check.py` (`max_crap: 10` on changed functions). A repository with `tools/code_health_check.py` keeps it instead (`--no-dry --json`), with no `crap_check.py`.
- A repository with its own `tests/test_architecture_invariants.py` keeps `python3 -m unittest tests/test_architecture_invariants.py -v`. Otherwise the **required** `architecture` hook runs `.factonio/architecture_check.py` against `.factonio/architecture_baseline.json`.
  - `mkdir -p build/factonio && python3 .factonio/architecture_check.py --sarif build/factonio/architecture-python.sarif` (a `sarif` report) fails on new ADP cycles or [Pure Core](https://factonio.omnim.ai/docs/reference/glossary/#term-pure-core) I/O imports (optional `enforce_sdp`).
  - Opt-in rule keys `init` never writes: `layers` (bottom to top) with `module_layers` (exact dotted module or prefix to layer), `fail_on_unmapped`, and `forbidden_edges` (`{from, to, reason?}`, exact/prefix or `fnmatch` patterns).
  - An upward import, function-local ones included, fails. Existing violations live in `layer_violations` / `forbidden_edge_violations`, `--write-baseline` keeps every rule key, and a malformed rule config exits `2`.
  - `--base REF` (default `FACTONIO_BASE_REF`, `--no-base` skips it) is a shrink-only ratchet against the baseline at `merge-base(REF, HEAD)`.
  - `--sarif PATH` writes deterministic SARIF 2.1.0 (mode `0o600`, inside `--root`): one error per new violation or ratchet failure, one `accepted` suppression per baselined violation.
- **JS/TS:** `lint-js` (oxlint SARIF with `--type-aware --type-check`) and `typecheck-js` (`tsrs --noEmit`, also when the repository only has `tsc`).
- Exclusive `tests-js` runs vitest, or `bun test` when bun is the Node manager or `bun test` is configured, into JUnit and the gated `build/factonio/coverage/lcov.info`, copied to `build/factonio/coverage-js.info`.
- `code-health-js` joins oxlint complexity with that copy by `crap_check.py`.
- `architecture-js` runs `depcruise --output-type json <target> > build/factonio/depcruise.json && python3 .factonio/depcruise_to_sarif.py build/factonio/depcruise.json build/factonio/architecture-js.sarif`, the gated `sarif` report, then ratcheted by `baseline_ratchet.py`.
- depcruise's JSON exits `0` even with violations, so the converter gates. `error` / `warn` / `info` become SARIF `error` / `warning` / `note`, `ignore` (a known violation under `--ignore-known`) an `accepted` suppression.
- The converter exits `1` on an `error` violation (SARIF still written), and `2` on invalid input or an output path outside the root or through a symlink.
- Always written: `crap_check.py`, `depcruise_to_sarif.py` and `oxlint-complexity.json`. `oxlintrc.json` only without an adopted oxlint.
- `dependency-cruiser.cjs` (three active rules plus commented layer-isolation and pure-core templates), `dependency-cruiser-known-violations.json` (`[]`) and `baseline_ratchet.py` only without adopted dependency-cruiser rules.
- Adopted rules get the ratchet over a root `.dependency-cruiser-known-violations.json` when it exists.
- **Go:** `lint-go` and `architecture-go` (depguard) run golangci-lint against `FACTONIO_BASE_REF` with SARIF to `build/factonio/`, using `.factonio/golangci.yml` unless the repository's own golangci config already enables that tool.
- `.factonio/golangci.yml`: `gocyclo` at 15, depguard denying `io/ioutil`, and a commented `files:`-scoped depguard rule keeping `internal/domain` off the adapters layer, with `net/http` as a package-boundary recipe.
- `tests-go` (exclusive) runs gotestsum plus gcov2lcov for JUnit and `build/factonio/lcov.info` (its report, removed after gating), copied to `build/factonio/coverage-go.info`.
- `code-health-go` joins `.factonio/golangci-complexity.yml` gocyclo SARIF with that copy in `.factonio/crap_check.py` (`max_crap: 10`, changed functions only).
- **Rust:** `lint-rust` pipes `cargo clippy --workspace --all-targets -D warnings` JSON through `clippy-sarif` to `build/factonio/clippy.sarif`.
- `tests-rust` (exclusive) runs `cargo llvm-cov --workspace --lcov` to the gated `build/factonio/lcov.info`, copied to `build/factonio/coverage-rust.info`.
- `deps-rust` runs `cargo deny --config .factonio/deny.toml check bans licenses sources`, or `cargo deny check bans licenses sources` when `cargo-deny` is configured (`deny.toml`, `.deny.toml`, `.cargo/deny.toml` or `.config/deny.toml`).
- `--config` is a top-level cargo-deny option. Advisories are not checked, because they need the network.
- `code-health-rust` joins `cargo clippy --workspace --all-targets` `cognitive_complexity` SARIF with `build/factonio/coverage-rust.info` by `.factonio/crap_check.py` (`max_crap: 10`, `changed_only: true`).
- Always `.factonio/clippy.toml` (`cognitive-complexity-threshold = 0`, read through `CLIPPY_CONF_DIR`) and `.factonio/crap_check.py`.
- `.factonio/deny.toml` only when no `deny.toml` is adopted: a permissive license allow-list, `bans` with a commented `wrappers` crate-boundary example, unknown registries and git sources denied.
- Its commented workspace recipe, `deny = [{ crate = "<core>", wrappers = ["<app>", "<cli>"] }]`, bans direct dependencies on a member crate except from the named members (every member is a bans-graph node).
- In a Cargo workspace (`[workspace]` in `Cargo.toml`) the `deps-rust` description points at it, with the same commands.

### Env runners

Where Harness commands run ([Manual](https://factonio.omnim.ai/docs/guides/env-runners/)).

- `mise` (`config_file`, `tools`) and `devcontainer` (`config_path`, `workspace_folder`) need the `mise` or `devcontainer` CLI with `docker` / `podman`, and run argv through `mise exec` or a `devcontainer` session container.
- **Host-only boundaries:** such a runtime only runs deterministic Harness commands (`setup_steps`, Doctor, hooks, read-only probes, `prove-red`). Git probes, gate-loosening detection, owner approval, hidden scenario isolation and every LLM worker session stay on the host.
- A `devcontainer.json` declaring the host-side `initializeCommand` is refused before anything spawns. Session containers are removed afterwards, and any `runtime` edit invalidates owner approval.

### Gap waivers

An owner's accepted missing gate ([Manual](https://factonio.omnim.ai/docs/learn/harness-and-gate-loosening/#gap-waivers)).

- Adding, editing (any field, `reason` included) or removing a waiver means `harness check --run-doctor --run-hooks` refuses to run until `hermes factonio harness approve <repo>` is re-run. A manifest without `gap_waivers` keeps its digest.
- Relative to the base commit, `harness check` (`Error:`), `harness audit` (`Warning:`) and Mechanical Verification block gate loosening, listing the waiver labels (`<gap>` or `<gap>@<stack>`) in `gate_loosening.loosened_gap_waivers`.
- Each live waiver is compared with its covering committed waiver: the same (`gap`, `stack`), else the all-stacks waiver of that `gap`.
- **Loosening:** a waiver with no covering committed waiver (a new one, or a re-targeted `gap` / `stack`, including a dropped `stack`) is `adds gap waiver '<label>'`.
- Removing `paths` or adding a glob not in the covering waiver's `paths` is `widens the paths of gap waiver '<label>'`. A committed waiver without `paths` covers every path.
- A changed waiver list that is invalid on either side (including a `stack` outside the manifest's effective Stack Packs, or a malformed `stack`) is `edits the committed gap_waivers`.
- Findings never echo `reason`, `paths` or an invalid `stack`.
- **Not loosening:** removing a waiver, removing a glob while keeping at least one, narrowing an all-stacks waiver to one stack without widening its paths, and editing only `reason`.
- Nor leaving an invalid `gap_waivers` list unchanged, or removing the live `gap_waivers` key (even when the committed list is invalid).
- Adding or widening a waiver needs explicit spec authorization and a `factonio_log_decision` countersign.
- A waiver skips no gate, so removing one restores none. The gate it covered stays missing until the owner adds a hook of that kind and re-approves.
- `harness audit` reports honored waivers (with `reason`) per category in its advisory `gap_report`, and unhonored ones only by label in `gap_report.unhonored_waivers`, never echoing their `reason`.

### Stateful-core gaps

`harness audit --json` always carries an advisory `stateful_core` block, even when the harness is missing or invalid or the directory is not a git repository. It flags likely stateful-core files that no `formal_spec` hook covers ([Manual](https://factonio.omnim.ai/docs/learn/formal-verification/#find-unmodelled-state-with-the-stateful_core-audit)).

- Schema v1: `gap: "formal_spec"`, `severity: "advisory"`, `blocking: false`, `scanned_files`, `scan_truncated`, `gaps`, `covered`, `waived` and `unhonored_waivers`.
- **Scanned:** tracked and untracked non-ignored regular, non-symlink `.py`, `.js` / `.mjs` / `.cjs` / `.ts` / `.mts` / `.cts`, `.go` and `.rs` files, at most the first 128 KiB of at most 4,000 files (sorted by path).
- **Skipped:** `.tsx`, `.jsx` and `.d.ts`, dot segments, test, fixture, example, vendored, build or docs directories, harness skip dirs, `regenerable_dirs`, and test or generated file names.
- **Flag rule:** a transition signal and a state signal. `signals` keep this order, each with the 1-based `line` of the first match (`null` for `path_token`).
  - `transition_table`: an assignment to a `*TRANSITIONS` / `*Transitions` / `*transitions` identifier.
  - `transition_fn`: a `transition*`, `next_state`, `apply_event`, `advance_state`, `set_state` or `change_state` function, camelCase too.
  - `state_type`: a `*State` / `*Status` / `*Phase` / `*Stage` enum or type.
  - `path_token`: a whole word such as `fsm`, `raft`, `ledger`, `lock`, `workflow`, `scheduler` or `state machine` in a directory or the file stem.
- **Partition:** each flagged file is in one list, sorted by `path`. `covered` when a `formal_spec` hook's `covers` glob matches it (`hooks` names them), else `waived` when an honored `formal_spec` gap waiver matches its stack and `paths`, else `gaps`.
- A waiver is honored only when the live `gap_waivers` list is valid and its label is not in `gate_loosening.loosened_gap_waivers`. Other labels (or `gap_waivers` for an invalid list) go to `unhonored_waivers`, and their files stay in `gaps`.
- `rationale` never echoes source text or a waiver `reason`.
- `stateful_core` never changes `drifted`, `severity`, `drift_classification`, `manifest_errors`, `warnings` or the exit code. The scan is read-only and deterministic and never follows a symlink.
- With `gaps`, text output prints one `stateful_core_gaps:` line per file and an `Advisory (non-blocking):` recommendation: a model from `hermes factonio harness formal-starter` and a `formal_spec` hook, or an owner-approved `formal_spec` gap waiver.

`harness audit` also always carries an advisory, non-blocking `gap_report` (schema v1). Like `stateful_core`, it never changes the drift verdict, exit code or `trail.db` evidence, and it writes nothing.

- The ten categories `static_check`, `tests`, `architecture`, `code_health`, `property_test`, `mutation`, `formal_spec` (its fallback status follows `stateful_core`), `visual_diff`, `o11y_check` and `flag_audit`.
- A `gated` / `waived` / `optional_only` / `gap` / `not_applicable` / `planned` status and `adopt` / `scaffold` / `migrate` / `waive` actions.
- Also the Top-4 `toolkit` opportunities, the storage advisories decidable from Repository files, `unhonored_waivers` and `opt_ins` (`{"o11y_check": "off"|"on", "flag_audit": "off"|"on"}`).
- **`o11y_check`:** `gap` with `adopt` / `waive` only when opted in and a configured `tracing_sdks` capability such as `opentelemetry-python` is detected, else `not_applicable`.
- **`flag_audit`:** `gap` with `waive` only when opted in and feature-flag signals are detected, else `not_applicable`.
- For both, a `gap` or `optional_only` status adds `scaffold` when a Stack Pack is `python`, `js_ts`, `go` or `rust` (see [O11y starters](#o11y-starters) and [Flag starters](#flag-starters)).
- The owner-only `o11y_check` / `flag_audit` [settings](#per-repository-settings) come from the one registered entry whose checkout `path` canonicalizes (`os.path.realpath`) to the audited root, named by slug, `owner/repo`, path or a symlink.
- An unregistered root (a Factonio worktree under `.worktrees/` or a subdirectory of a checkout included), an unreadable `repos.json` or two entries sharing that path read both as `off`.
- **Precedence:** `gated` (a required committed hook always runs, whatever the setting) > `waived` > `optional_only` > `not_applicable` with no actions while `off`, even with detected signals > `gap` when `on` and detected > `not_applicable`.
- With both `off`, `harness audit` text prints no `o11y_check` or `flag_audit` line for a category with no committed hook and no honored waiver. A committed optional hook still prints `optional_only`, an honored waiver `waived`.
- `harness init --dry-run --json` reports feature-flag signals as `profile.feature_flags` (`detected`, `sdks` sorted by (`stack`, `name`), sorted `registries` and `registry_formats` mapping each to its format id), never written to harness.json.
- An SDK signal is a root manifest of a detected Top-4 stack declaring an OpenFeature, LaunchDarkly, Unleash, Flagsmith or GrowthBook SDK (`openfeature` / `launchdarkly` / `unleash` / `flagsmith` / `growthbook`).
- Analytics SDKs such as PostHog are no signal (see the [Stack Support Matrix](stack-support.md#stack-support-matrix)).
- A registry signal is a regular, non-symlink root `flags.json` / `.factonio/flags.json` of at most 1 MiB, a strict-JSON (no NaN/Infinity) registry in one of three formats.
  - `factonio`: a JSON object with integer `schema_version: 1` and a `flags` list.
  - `openfeature_cli`: a CNCF OpenFeature CLI `flag-manifest.json`, a non-empty `flags` object whose every entry has a `flagType` of `boolean`, `string`, `integer`, `float`, `number` or `object` and a `defaultValue` key, `null` included.
  - `flagd`: a CNCF `flagd` `flags.json`, a non-empty `flags` object whose every entry has a `state` of `ENABLED` or `DISABLED`, a `variants` object and a string `defaultVariant`.
- Other top-level keys (`$schema`, `$evaluators`, `metadata`) are ignored. Mixed OpenFeature CLI / `flagd` entries, an empty `flags` object, the `flagd` array form and any other shape are no registry.

### Opt-in opportunities

The two owner-only opt-in checks that `harness init` offers ([Manual](https://factonio.omnim.ai/docs/cookbooks/onboard-existing-repo/#onboard-the-harness-adopt-first)).

- `harness init <repo> [--dry-run] --json` (and `factonio_bootstrap_verify` `action=init`) adds `opt_in_opportunities` to every non-refused result: always exactly two entries, `o11y_check` then `flag_audit`, whatever is detected.
- Each is `{"category", "title", "setting", "detected", "signals", "command"}`, with `title` `O11y Tracing` / `Feature Flags`.
- `setting` is the [per-Repository setting](#per-repository-settings) (`off` / `on`) of the entry registered at the canonical root, resolved like `gap_report`. `detected` is `true` iff `signals` is non-empty.
- `signals`: for `o11y_check` the sorted configured `tracing_sdks` names (`opentelemetry-python`). For `flag_audit` the sorted unique `profile.feature_flags` SDK vendors, then each registry as `<path> (<format>)` in path order (`["openfeature", "flags.json (flagd)"]`).
- `command` is `hermes factonio update <slug> --o11y-check on` / `--flag-audit on` while the setting is `off` and the root is registered, else `null`.
- The human output (dry-run and real) prints this block right after the `  Stack:` line:

```text
  Opt-in checks (owner-only, per Repository, default off):
    O11y Tracing (o11y_check): off | detected: opentelemetry-python | enable: hermes factonio update acme-app --o11y-check on (or Dashboard Repo Policy Settings)
    Feature Flags (flag_audit): on | detected: openfeature, flags.json (flagd)
```

- An `on` entry prints no `| enable:` suffix, and an unregistered `off` root prints `| enable: register the Repository first (hermes factonio add)`.
- Nothing about these entries is written to `harness.json` or `verify.md`. `harness audit` never advertises them, so an `off` setting keeps the audit quiet.
- Tracing plus flags follows the OpenTelemetry feature-flag semantic conventions, and the OpenFeature SDKs' OpenTelemetry hooks emit the events.
- Each evaluation emits a `feature_flag.evaluation` event (or span event) on the active span with `feature_flag.key` (the flag key), `feature_flag.result.variant` (the served variant) and `feature_flag.provider.name` (the provider, e.g. `flagd`).
- `otel_traces` checks `required_attributes` on each span's (or its resource's) `attributes`, and `required_events` on the span events. Gate evaluations with this, plus `"required_attributes": ["service.name"]` for the spans:
  - `"required_events": [{"name": "feature_flag.evaluation", "attributes": ["feature_flag.key", "feature_flag.provider.name", "feature_flag.result.variant"]}]`
- A report without any `feature_flag.evaluation` span event is one violation. Each listed attribute missing on some of those events (their own `attributes`, never the span's or resource's) is one more.

### Formal starters

A runnable starter kit for a `formal_spec` hook ([Manual](https://factonio.omnim.ai/docs/learn/formal-verification/#start-a-model-with-formal-starter)).

- `hermes factonio harness formal-starter <repo> --stack python|js_ts|go|rust [--name <module>] [--backend quint|tlc] [--dry-run] [--json]`. `--name` defaults to `state_machine` and must match `^[a-z][a-z0-9_]{0,47}$`, not a Quint reserved word.
- The Quint kit in `.factonio/formal/`: `<name>.qnt`, `<name>_trace.json` (a trace config for `harness verify-trace`) and `<name>_trace_emitter.<py|mjs|go|rs>`.
- The model: `phase` `idle` -> `running` -> `done`, counters `started` / `completed`, actions `init`, `start`, `finish(ok)`, `reset`, `stutter`, `step`, invariant `safety_inv`.
- `--backend tlc` writes `<name>.tla` and `<name>_tla_trace.json` instead, plus the same emitter. `--backend` defaults to `quint`, and both kits share the emitter path, so give the second one another `--name`.
  - `<name>.tla` is the same job as module `<name>`: `Init`, actions `start`, `finish(ok)`, `reset`, `Next` bounded to `MaxStarts == 3` runs for exhaustive checking, `Spec` with `WF_vars(Next)`, invariant `safety_inv`, temporal property `Progress`.
  - `<name>_tla_trace.json` has `backend: "tlc"`, `mode: "check"`, `specification: "Spec"`, `invariants`, `properties`, and the same `state_vars` and `event_actions`.
  - With `java` on `PATH` and `$FACTONIO_TLA2TOOLS_JAR` set to the absolute path of `tla2tools.jar`, `harness verify-model <repo> --config .factonio/formal/<name>_tla_trace.json` runs SANY then exhaustive TLC. `harness verify-trace` replays the emitter's demo trace against it.
  - `verify-model` exits `0` on a pass, and `1` when a model-check step fails or cannot run (`unrunnable`).
  - It exits `2` with nothing run on invalid arguments or config: a missing `--config`, a `--trace`, a missing, unreadable or malformed config, an absolute or `..` `--spec`, or a non-positive `--timeout`.
- Emitters are stdlib-only and directly runnable (`python3`, `node`, `go run`, or `rustc --edition 2021` then the binary), via `run_emitter`.
- Each prints the same 9-line demo trace (`demo_success`, `demo_retry`), byte-identical across the four languages. Lines are compact, sorted-key JSON, with `args` omitted when empty and no `ts`.
- An emitter fails closed (writing nothing) on a non-identifier event or key, a bad `trace_id`, a trace not starting with an arg-less `init`, a line over 65,536 bytes, or more than 2,000 records.
- It also fails closed on any value other than a bool, an integer within +/-(2^53-1), a printable-ASCII string without `"` / `\`, or a homogeneous list of those.
- **Never clobbers:** when any target path exists (a dangling symlink included), or `.factonio` / `.factonio/formal` is a symlink or not a directory, it writes nothing and exits 1. It reports `refused: true` with the blocking paths in `existing` (`REFUSED:`).
- A failed write removes every file and directory it created. `--dry-run` returns each file's `content` instead (`WOULD WRITE:`), and `--force` is rejected.
- It never edits `harness.json`, registers a hook or adds a gap waiver. After adapting the model, trace config and emitter calls, the owner declares the `formal_spec` hook (`covers`, `sync_commit`, `trace_config`) and approves it.

#### Dedicated formal verifiers (Kani, CBMC, Lean 4)

Kani, Lean 4 and CBMC, detected adopt-first, never scaffolded ([Manual](https://factonio.omnim.ai/docs/learn/formal-verification/#dedicated-formal-verifiers)).

- `profile.capabilities.formal_verifiers` lists `kani` (stack `rust`, `env RUSTC_WRAPPER= cargo kani`), `configured` from a root `Cargo.toml` `[package.metadata.kani]` / `[workspace.metadata.kani]` table, a `kani` / `kani-verifier` dependency, or `cfg(kani)` in a `[lints.rust]` / `[workspace.lints.rust]` `unexpected_cfgs` `check-cfg`.
- `lean4` (`lake build`) from a root `lakefile.lean`, `lakefile.toml` or `lean-toolchain`, and `cbmc` (`cbmc --unwinding-assertions`) from a root `.cbmc.json` / `cbmc.json` or a `cbmc/` / `proofs/cbmc/` tree.
- A binary only on `PATH` is `installed: true, configured: false` and never enters `toolkit.adopted`.
- Gate them with an exit-code-only `formal_spec` hook (`covers`, `sync_commit`, `covered_sha256`, `bounds`, `mutation_proof`, no `trace_config`), see [verify-formal verifiers](../skills/verify-formal/references/verifiers.md).

### O11y starters

A stdlib-only OTLP/JSON span capture ([Manual](https://factonio.omnim.ai/docs/guides/observability-tracing/#scaffold-a-capture-with-o11y-starter)).

- `hermes factonio harness o11y-starter <repo> --stack python|js_ts|go|rust [--dry-run] [--json]` writes exactly `.factonio/o11y/otlp_capture.<py|mjs|go|rs>`, with no OpenTelemetry SDK. A Repository already on one can `adopt` its OTLP/JSON file export instead.
- Capture API: create a capture with a service name, start spans (name, optional attributes, optional parent), set attributes, end a span (optionally as an error), then serialize or write it.
- Spans use wall-clock nanoseconds and ids unique within the capture (OS CSPRNG, while Rust hashes the time and a counter through `RandomState`).
- Attribute values map string, bool, 64-bit integer and finite float to `stringValue`, `boolValue`, `intValue` and `doubleValue`. Anything else fails closed.
- With no arguments (`run_demo`), each capture prints the same byte-identical OTLP/JSON document: one `service.name` resource, one trace with a 5 ms root span and a 2 ms child, no errors. `--out <path>` writes it instead, creating parent directories.
- `otel_traces` reads it as `spans: 2`, `traces: 1`, `error_spans: 0`, `orphan_spans: 0`, `duration_ms: 5.0`, `p95_duration_ms: 5.0`.
- `--json` reports `ok`, `written`, `dry_run`, `repo`, `repo_path`, `stack`, `files` (`path`, `role: "capture"`, plus `content` with `--dry-run`), `run_demo`, `next_steps` and `suggested_hook`.
- `suggested_hook` is a required `o11y_check` hook running the demo with `--out build/factonio/o11y/spans.json`, `report` `{"parser": "otel_traces", "path": "build/factonio/o11y/spans.json", "required_attributes": ["service.name"]}`. Replace the demo with an instrumented run before the owner declares it in a schema-v4 `harness.json`.
- **Never clobbers:** an existing target (a dangling symlink included), or a symlinked or non-directory `.factonio` / `.factonio/o11y`, writes nothing and exits 1. It reports `refused: true` with the blocking paths in `existing` (`REFUSED: ... (nothing written)`).
- `--force`, `--name`, a missing `--stack` and an unknown `--stack` are refused the same way. A failed write removes everything it created, `--dry-run` writes nothing (`WOULD WRITE:`), and it never edits `harness.json`.

### Flag starters

A stdlib-only feature-flag audit and its registry ([Manual](https://factonio.omnim.ai/docs/guides/feature-flags/#scaffold-the-audit-with-flag-starter)).

- `hermes factonio harness flag-starter <repo> [--dry-run] [--json]` writes `.factonio/flag_audit_check.py` (role `script`, writes a `flag_audit` report, see [Report Parsers](#report-parsers)) and `.factonio/flags.json` (role `registry`), `{"schema_version": 1, "flags": [], "lookup_patterns": []}`.
- **Registry:** `{"schema_version": 1, "flags": [{"key", "status", "owner"?, "expires_at"?, "default"?, "description"?}], "lookup_patterns"?: [regex]}`. `key` matches `^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}$` (unique), `status` is `active`, `permanent`, `stale` or `expired`.
- `expires_at` is a `YYYY-MM-DD` calendar date, and a flag has a default when `default` is non-null. At most 32 `lookup_patterns` of at most 512 characters, each a valid regex with exactly one capture group (the key).
- `--registry` also accepts a CNCF OpenFeature CLI manifest (`flagType` + `defaultValue`, a default when `defaultValue` is non-null) or a `flagd` `flags.json` (`state` + `variants` + `defaultVariant`, a default when the default variant's value is non-null).
- Their flags are `active` with an optional string `owner` and `expires_at`, and all entries must be of one format.
- **Script:** `python3 .factonio/flag_audit_check.py [--root .] [--registry .factonio/flags.json] [--out build/factonio/flag-audit.json] [--as-of YYYY-MM-DD] [--telemetry PATH]... [--eval-log PATH]... [--require-runtime-proof]`. Relative `--registry` / `--out` resolve against `--root`.
- It scans git-tracked plus untracked non-ignored files (a directory walk outside git) with extension `.py`, `.js`, `.jsx`, `.mjs`, `.cjs`, `.ts`, `.tsx`, `.mts`, `.cts`, `.go` or `.rs`.
- It skips `.git`, `.factonio`, `node_modules`, `vendor`, `target`, `dist`, `build`, `.venv`, `venv`, `__pycache__`, symlinks, non-regular files and files over 1 MiB.
- Built-in OpenFeature lookups take a string-literal key, each optionally with the `_details` / `Details` suffix. Registry `lookup_patterns` apply to every scanned file.
  - Python `.get_<boolean|string|integer|float|object>_value("k"`, Go `.<Boolean|String|Int|Float|Object>Value(<ctx>, "k"`, Rust `.get_<bool|string|int|float|struct>_value("k"`.
  - JS/TS `.get<Boolean|String|Number|Object>Value("k"` (also `'k'` / `` `k` ``), React `use<Boolean|String|Number|Object>FlagValue("k"` and `useFlag("k"`.
- Each match is one reference, and a key missing from the registry is an `undeclared_references` entry. `references_count` counts non-test files only.
- Test files sit under a `tests/`, `test/`, `__tests__/` or `spec/` segment, or are named `test_*.py`, `*_test.py`, `*_test.go`, `*.test.<ext>` or `*.spec.<ext>`. A test file containing `factonio-flag: <key>=on` / `=off` sets `tested_on` / `tested_off`.
- Python only: a bare-identifier key (Unicode names included) bound exactly once in its module to a plain single-line string literal (no backslash or quote character) resolves like that literal. Stdlib `ast` reads every binding, `NAME = "k"` / `NAME: T = "k"`.
- A Python file that does not parse has no constants, so its identifier keys are `dynamic_references`. JS/TS, Go and Rust resolve plain string-literal keys only: no constant-binding parsing.
- Constants from other files are not followed.
- A key argument may span lines and ends at its first top-level `,` / `;` or unmatched closing bracket (at most 4096 characters). A literal key counts only when it is the whole key argument, comments around it ignored and string literals skipped when finding its end.
- Across all four stacks (Python, JS/TS, Go, Rust), every other non-empty key argument of a built-in lookup in a non-test file is a `dynamic_references` entry (`{"file", "line", "expression"}`).
  - Examples: a JS/TS, Go or Rust identifier such as `const BETA = "beta"; useFlag(BETA)`, a JS/TS template such as `` `flag-${x}` ``, a concatenation, a call, a dotted name, a keyword argument, or an ambiguous, reassigned or unknown Python name.
  - Line breaks inside the call count as whitespace, whitespace is collapsed and the expression truncated to 120 characters. Sorted by file, line and expression (`[]` when none).
- **Runtime proof:** repeatable `--telemetry PATH` (OTLP/JSON) and `--eval-log PATH` (JSONL) add runtime flag evaluations to the test markers. Relative paths resolve against `--root`.
  - Each file is a regular, non-symlink, UTF-8 file of at most 16 MiB of strict JSON (no duplicate object keys, no NaN/Infinity): one whole document, else one per non-blank line. A blank file is invalid.
  - A `--telemetry` document is an object with a `resourceLogs` and/or `resourceSpans` list. Every traversed `resourceLogs`, `scopeLogs`, `logRecords`, `resourceSpans`, `scopeSpans`, `spans` and `events` must be a list of objects.
  - A `feature_flag.evaluation` is read from its own `attributes[]` (a list of `{"key": <unique non-empty string>, "value": <object>}`). Other records, events and spans are ignored, and a file without evaluations is valid.
  - It is a log record `resourceLogs[].scopeLogs[].logRecords[]` with `eventName` `feature_flag.evaluation`, a span event `resourceSpans[].scopeSpans[].spans[].events[]` with `name` `feature_flag.evaluation`, or a dedicated span `resourceSpans[].scopeSpans[].spans[]` with that `name`.
  - One carrying `error.type` proves nothing and is skipped. Otherwise `feature_flag.key` must be a non-blank `stringValue`, `feature_flag.result.variant` a `stringValue`, and a scalar value or a variant is required.
  - `feature_flag.result.value` may be a `boolValue`, `stringValue`, `intValue` (integer or decimal string) or finite `doubleValue`. `arrayValue`, `kvlistValue`, `bytesValue` or `{}` carry no scalar value.
  - Each `--eval-log` document is an object `{"key": <non-blank string>, "value"?: <bool, string, integer or finite number>, "variant"?: <string>}` with a value or a variant (other keys ignored).
  - Evaluations of keys missing from the registry are ignored.
- **Branch-proof rules**, first match per evaluation:
  1. A boolean value proves `on` (`true`) or `off` (`false`).
  2. The variant, else a string value, that is `on` / `true` / `enabled` proves `on`, and `off` / `false` / `disabled` proves `off` (trimmed, case-insensitive).
  3. Equal to the registry default proves `off`, different proves `on`. That is the flagd `defaultVariant` against the variant, else a v1 `default`, OpenFeature CLI `defaultValue` or flagd default-variant value against a non-boolean value (same kind only: `1` equals `1.0` but not `"1"`).
  4. Otherwise at least two distinct unclassified variants or values (`1` and `1.0` are one) of a flag prove both branches, and a single one proves nothing.
- `tested_on` / `tested_off` are the runtime proof OR-ed with the test markers, and without these options the report is unchanged. `--require-runtime-proof` ignores the markers and needs at least one `--telemetry` or `--eval-log`.
- **Report:** `as_of` is `--as-of`, else `SOURCE_DATE_EPOCH` (UTC date), else today in UTC. Flags are sorted by `key` and `undeclared_references` by (`key`, `file`, `line`), so the output is byte-identical across runs.
- It is written atomically, creating the parent directory. The script is read-only towards git (`--no-optional-locks`).
- Exit `0` whenever a report is written, findings included (the `flag_audit` gate judges them). Exit `2` with nothing written, an existing report left untouched and a message on stderr for a usage error, an invalid registry or invalid runtime evidence.
  - Invalid registry: a wrong `schema_version`, a duplicate or invalid key, an unknown status, a bad date, or an invalid or not-exactly-one-group `lookup_patterns` regex. Also a non-list, duplicate JSON object keys, NaN/Infinity, invalid UTF-8, or a missing, symlinked or oversized registry.
  - Invalid runtime evidence: a missing, symlinked, non-regular, oversized, blank, non-UTF-8 or malformed `--telemetry` / `--eval-log` file, or `--require-runtime-proof` alone.
- `--json` reports `action`, `ok`, `written`, `dry_run`, `repo`, `repo_path`, `files` (`path`, `role`, plus `content` with `--dry-run`), `run_audit`, `hook` and `next_steps`.
- `hook` is a ready-to-paste, required schema-v4 `flag_audit` hook running `python3 .factonio/flag_audit_check.py --out build/factonio/flag-audit.json` with `report: {"parser": "flag_audit", "path": "build/factonio/flag-audit.json"}` (default thresholds), for the owner to declare and approve.
- **Never clobbers:** an existing target (a dangling symlink included) or a symlinked or non-directory `.factonio` writes nothing and exits 1, with `refused: true` and the blocking paths in `existing` (`REFUSED: ... (nothing written)`). `--force`, `--stack` and `--name` are rejected (`Error:`, exit 1).
- A failed write removes everything it created, and `--dry-run` writes nothing (`WOULD WRITE:`). It never edits `harness.json`, registers a hook or approves anything, and it is not owner-only.

### Architecture starters

A ratcheted Go or Rust dependency-graph check ([Manual](https://factonio.omnim.ai/docs/guides/architecture-and-structure-starters/#architecture-starters)).

- `hermes factonio harness arch-starter <repo> --stack go|rust [--dry-run] [--json]` writes `.factonio/architecture_graph_check.py` (role `script`, stdlib-only) and `.factonio/architecture_graph_baseline.json` (role `baseline`), an empty schema-v1 rule baseline.
- `python3 .factonio/architecture_graph_check.py --source go|rust [--root .] [--baseline .factonio/architecture_graph_baseline.json] [--write-baseline] [--json] [--base REF | --no-base] [--sarif PATH]` reads the graph from the toolchain, never from sources.
- **`go`:** `go list -json ./...` in `--root` with `GOFLAGS=-mod=readonly` and `GOPROXY=off`, the rest of the environment kept. Nodes are the listed packages (full import paths).
  - An import is internal inside a listed module path (`Module.Path`, else the root `go.mod` `module`), and every other import, the standard library included, is external.
  - `TestImports` / `XTestImports` count only with `include_test_imports: true`. A failing `go list`, or a package carrying `Error`, non-empty `DepsErrors` or `Incomplete`, exits 2.
  - A package with non-empty `IgnoredGoFiles` (a build-constraint blind spot) is a `go-ignored-files` violation unless `allow_ignored_go_files: true`.
- **`rust`:** `cargo metadata --format-version 1 --no-deps --offline`, with the `workspace_members` crates as nodes. Normal dependencies always count, `dev` ones only with `include_dev_deps: true`, `build` ones only with `include_build_deps: true`.
- **Rules:** `layers` (bottom -> top), `module_layers` (an exact package / crate or prefix, longest key wins, to a layer), `fail_on_unmapped`, `forbidden_edges` (`{"from", "to", "reason"?}`), `pure_core_modules` and `pure_core_forbidden_imports`.
  - `pure_core_forbidden_imports` defaults: Go `database/sql`, `net`, `net/http`, `os/exec`, `syscall`. Rust `diesel`, `hyper`, `reqwest`, `rusqlite`, `sqlx`, `tokio` (cargo sees crates only, so `std` modules are invisible).
  - Patterns are an exact name or prefix (`/`-separated for Go, `-` / `_`-separated for Rust), or `fnmatchcase` when they contain `*?[`.
- Exit 1 on a new cycle among internal nodes not contained in a baselined `cycles` entry, or a new upward internal edge or unmapped node (`layer_violations`).
- Also on a new internal or external edge matching a forbidden edge (`forbidden_edge_violations`), or a new forbidden import of a pure-core node (`pure_core_violations`).
- A malformed baseline exits 2: a wrong `schema_version`, a `source` other than `--source`, a non-boolean knob, a bad rule or recorded set, or NaN.
- `--write-baseline` records the current sets and keeps every rule key verbatim. The starter baseline round-trips byte-identically on a clean graph.
- `--base REF` (default `FACTONIO_BASE_REF`, `--no-base` skips it, git runs `--no-optional-locks`) compares the live baseline with its copy at `merge-base(REF, HEAD)`.
  - It fails when a recorded set grew, or a layer, `module_layers` entry, forbidden edge, pure-core module or forbidden import was dropped.
  - It fails when `fail_on_unmapped` / `include_test_imports` / `include_dev_deps` / `include_build_deps` went from `true` to `false`, or `allow_ignored_go_files` from `false` to `true`.
- `--sarif PATH` atomically writes a deterministic SARIF 2.1.0 log (mode `0o600`, confined to `--root`, parent must exist, symlinks refused with exit 2).
- It has one `error` per new violation or ratchet failure and one `accepted` suppression per baselined violation, at the package's first Go file or the crate's `Cargo.toml`.
- `--json` reports `action`, `ok`, `written`, `dry_run`, `repo`, `repo_path`, `stack`, `files` (`path`, `role`, plus `content` with `--dry-run`), `run_check`, `next_steps` and `suggested_hook`, a required `architecture` hook:
  - `mkdir -p build/factonio && python3 .factonio/architecture_graph_check.py --source <stack> --sarif build/factonio/architecture-<stack>.sarif` with `report: {"parser": "sarif", "path": "build/factonio/architecture-<stack>.sarif"}`.
- **Never clobbers:** an existing target (a dangling symlink included) or a symlinked or non-directory `.factonio` writes nothing and exits 1, with `refused: true` and the blocking paths in `existing` (`REFUSED: ... (nothing written)`).
- So do `--force`, `--name`, `--backend`, a missing `--stack` and an unknown `--stack`. A failed write removes everything it created, `--dry-run` writes nothing (`WOULD WRITE:`), and it never edits `harness.json`.

### Structure starters

A git-relative file-size check plus a linter recipe ([Manual](https://factonio.omnim.ai/docs/guides/architecture-and-structure-starters/#structure-starters)).

- `hermes factonio harness structure-starter <repo> [--stack python|js_ts|go|rust|generic] [--dry-run] [--json]` (default `generic`) writes `.factonio/structure_check.py` (role `script`, stdlib-only) and `.factonio/structure.json` (role `config`).
- Unless the stack is `generic`, it also writes one recipe (role `recipe`). Existing `oxlintrc.json`, `oxlint-complexity.json`, `golangci-complexity.yml` and `clippy.toml` starters are unchanged.
  - `.factonio/ruff-structure.toml`: `PLR0912` / `PLR0913` / `PLR0915`, 12 branches, 5 arguments, 50 statements (stable rules, no `--preview`).
  - `.factonio/oxlint-structure.json`: every category `off`, `eslint/max-params` 5, `eslint/max-depth` 4, `eslint/max-lines-per-function` 50 without blank lines and comments.
  - oxlint resolves `ignorePatterns` against the config's directory, so the command passes `--ignore-pattern` for the root `build/`, `dist/`, `coverage/`, `node_modules/` and `.factonio/`.
  - `.factonio/golangci-structure.yml`: golangci-lint v2, `relative-path-mode: wd`, `funlen` 60 lines / 40 statements, `nestif` 5, no issue truncation, via `golangci-lint run --config .factonio/golangci-structure.yml --output.sarif.path=<file> ./...`.
  - `.factonio/clippy-structure/clippy.toml`: `too-many-arguments-threshold = 5`, `too-many-lines-threshold = 50`, in its own directory because `CLIPPY_CONF_DIR` names the directory holding `clippy.toml`.
  - `CLIPPY_CONF_DIR="$PWD/.factonio/clippy-structure" cargo clippy --workspace --all-targets -- -A clippy::all -D clippy::too_many_arguments -D clippy::too_many_lines`.
- **Config:** `schema_version: 1`, `max_file_loc` (int >= 1, the starter uses 500), `include`, `exclude` and `overrides`.
  - `include`: a non-empty list of repository-relative POSIX globs (the stack's source extensions, `src/**/*` for `generic`).
  - `exclude`: default `[]`. The starter excludes `.factonio/**`, `.venv/**`, `build/**`, `dist/**`, `node_modules/**`, `target/**`, `vendor/**`.
  - `overrides`: glob -> int >= 1. The most specific match wins: an exact path, then the longest literal prefix, then the longest pattern, then the smallest limit.
  - `*`, `?` and `[...]` stay inside one `/` segment, and a `**` segment spans zero or more (`**/*.py` matches `a.py` and `a/b/c.py`). Matching is a backtracking-free dynamic program.
  - Exit 2: unknown keys, booleans for ints, NaN, duplicate keys, and globs that are empty, absolute, contain `\`, have an empty / `.` / `..` segment, an unclosed `[` or a reversed range (`[z-a]`). So does a missing or non-regular `--config` (a directory, FIFO or any symlink).
- `python3 .factonio/structure_check.py [--root .] [--config .factonio/structure.json] [--base REF | --no-base] [--sarif PATH] [--json]` reads `git ls-files -z` plus untracked, non-ignored files (`--no-optional-locks`).
  - Outside git it is a bounded walk skipping `.git`, filtered by `include` / `exclude`. Symlinks are skipped, never followed.
  - A matched file's LOC is `len(text.splitlines())`. An unreadable, non-UTF-8 or NUL-containing matched file exits 2 (never skipped).
- **Git-relative ratchet (no baseline file):** with `--base REF` (default `FACTONIO_BASE_REF`), a file over its limit fails only when it is absent at `merge-base(REF, HEAD)` or grew. With `--no-base` or neither set, every oversized file fails.
  - When `structure.json` exists at the merge-base, raising `max_file_loc`, removing an `include` glob, adding an `exclude` glob, removing or raising an override, or giving any file in scope a higher effective limit is a ratchet failure.
  - New `overrides` entries may not exceed the merge-base `max_file_loc` (a literal path: its merge-base limit) or shadow a stricter committed override they may overlap, whatever files exist.
  - A merge-base path that was a directory, symlink or submodule is never grandfathered, and a missing or corrupt merge-base object exits 2.
  - Exit 0 pass, 1 violation or ratchet failure, 2 usage, config, unreadable-file, git or write error (never a traceback).
- `--sarif PATH` atomically writes a deterministic SARIF 2.1.0 log (mode `0o600`, confined to `--root`, parent must exist, every directory component opened with `O_NOFOLLOW`, symlinks refused with exit 2).
- It has one `error` per violation (`file-loc`) or ratchet failure (`structure-ratchet`, at the config path) and one `accepted` suppression per grandfathered file.
- `structure_check.py --json` reports `ok`, `base`, `checked_files`, `violations`, `grandfathered` and `ratchet_failures`.
- `harness structure-starter --json` reports `action`, `ok`, `written`, `dry_run`, `repo`, `repo_path`, `stack`, `files` (`path`, `role`, plus `content` with `--dry-run`), `run_check`, `next_steps` and `suggested_hooks`:
  - A required `code_health` hook `structure` running `mkdir -p build/factonio && python3 .factonio/structure_check.py --sarif build/factonio/structure.sarif` with `report: {"parser": "sarif", "path": "build/factonio/structure.sarif"}`.
  - Except for `generic`, a required `code_health` hook `structure-<stack>` running the recipe, gated by `sarif` at `build/factonio/structure-<python|js|go>.sarif` (Rust by clippy's exit code).
- **Never clobbers:** an existing target (a dangling symlink included) or a symlinked or non-directory `.factonio` (or `.factonio/clippy-structure`) writes nothing and exits 1, with `refused: true` and the blocking paths in `existing` (`REFUSED: ... (nothing written)`).
- So do `--force`, `--name`, `--backend` and an unknown `--stack`. A failed write makes a best-effort cleanup of what it created, `--dry-run` writes nothing (`WOULD WRITE:`), and it never edits `harness.json`.

### Report parsers

A hook passes only when its command passes **and** its report meets every threshold ([Manual](https://factonio.omnim.ai/docs/reference/report-parsers/)).

- A schema-v3 (or later) hook may declare `report`: `parser`, a Repository-relative `path`, `thresholds`, `required_attributes` and `required_events` on `otel_traces` only, and `quarantined_tests` on `junit` only.
- `parser`: `sarif`, `mutation_v2`, `code_health`, `junit`, `lcov`, `coverage_py`, `flag_audit`, `otel_traces`, `cobertura`, `jacoco` or `journey_perf`.
  - Only a `flag_audit` hook accepts `flag_audit` and only an `o11y_check` hook accepts `otel_traces`, both hook kinds needing a schema-v4 harness.json.
  - `journey_perf` needs a required `custom` hook of a schema-v4 harness.json and its `journeys` (see [Journey contracts](#journey-contracts)).
- Parsing runs on the host, never in a runner session. The parsers are zero-I/O, and the report path is confined to the checkout (no `..`, absolute paths, `.git/` or `.factonio/`), opened without following any symlink and capped at 16 MiB.
- A malformed, oversized or non-finite report fails closed (`ReportParseError`, `ok: false`).
- Every `report` is part of the owner approval digest (re-run `hermes factonio harness approve <repo>` after editing one).
- Gate loosening: a removed report, a changed parser or path, a weakened threshold, a dropped required attribute or required event (or an attribute of one), a new quarantined test or a later quarantine `expires_at`.
- **`code_health`:** the `dry` (clone check) key is optional, and without it `dry_failed` is `null`. A present `dry` is validated strictly: `ran: true, ok: false` gives `1`, else `0`, and an explicit `null` or non-boolean `ran` / `ok` fails closed.
  - `max_dry_failed` defaults to `null` (unbounded), so a failed clone check gates only when a hook declares it.
  - An explicit `max_dry_failed: 0` keeps the old behavior and fails closed (`dry_failed is undefined (null) but max_dry_failed is 0`) on a report without `dry`.
  - The default moved from `0` to `null`, so a `code_health` hook that omitted `max_dry_failed` re-approves once. One that declared it keeps its digest.
- **`junit`** (JUnit XML, `.xml`, on `property_test` and `custom` hooks) recomputes `tests`, `passed`, `failures`, `errors` and `skipped` from every `<testcase>` at any depth under a `<testsuites>` or `<testsuite>` root, ignoring suite-level count attributes.
  - A testcase with an `<error>` child is an error, else with `<failure>` a failure, else with `<skipped>` skipped, else passed.
  - Findings are the failed and errored testcases (`<classname>.<name>: <message>`, with `path` / `line` from the testcase `file` / `line`). Defaults: `max_failures: 0`, `max_errors: 0`, `min_tests: 1`.
  - It fails closed on a DOCTYPE, an entity declaration, an external or undefined entity reference, an unknown encoding, any other root element, or a non-positive / non-decimal `line`.
  - `junit` gates one file, so merge per-class `TEST-*.xml` files (Maven Surefire, Gradle) into one `<testsuites>` document, e.g. with `junit-merge`.
- **`quarantined_tests`** (only `junit` opts in, any other parser rejects it): a list of 1–64 objects with exactly the keys `test`, `owner`, `expires_at` and `reason`.
  - `test` is the exact canonical test id your runner uses (no `classname.name` fallback), 1–256 printable single-line characters without surrounding whitespace, unique across the list.
  - `owner` is 1–128 such characters, `reason` 1–256, and `expires_at` a calendar day `YYYY-MM-DD`, the last UTC day the quarantine is active.
  - Canonicalized sorted by `test`, each entry rendered as `{"expires_at", "owner", "reason", "test"}`, and carried in the canonical `report` only when declared, so every other report keeps its approval digest.
  - Factonio reads the host UTC date once per harness run, never `SOURCE_DATE_EPOCH` or a hook-supplied date, and exports the ids active on it (`as_of <= expires_at <= as_of + 90 days`) as `FACTONIO_QUARANTINED_TESTS`.
  - That is a JSON array string such as `["pkg.Suite.test_flaky"]`, identical under `host`, `mise` and `devcontainer`, and unset when the hook declares no quarantines.
  - The hook's own runner must skip or tolerate those tests. Factonio never tolerates a non-zero exit code or rewrites the parsed counts.
  - The result gains `as_of` and the `quarantined_tests` ids. An expired entry (`expired_quarantine`) or one more than 90 days out (`quarantine_horizon_exceeded`, e.g. `9999-12-31`) is a violation, failing the hook until renewed or removed.
  - Gate loosening: quarantining a test the committed report does not, adding a `report` with `quarantined_tests` to a hook committed without one, or moving a committed `expires_at` later. Removing an entry or moving its expiry earlier is free.
- **`lcov`** (LCOV tracefile, `.info` / `.lcov`) and **`coverage_py`** (coverage.py `coverage json`, `meta.format` 2 or 3, `.json`) run on `code_health`, `property_test` and `custom` hooks.
  - They expose each file's covered and missed line sets and recompute `file_count`, `line_count` (instrumented lines), `covered_line_count` and `line_coverage` from the line records, ignoring the report's own `LF` / `LH` / `summary` / `totals`.
  - `line_coverage` is `100 * covered / instrumented`, `null` when nothing is instrumented. Duplicate `lcov` records of one file merge: a line is covered when any record hits it.
  - They publish `min_line_coverage` (default `null`), and a percentage bound above `100` is a schema error.
  - `lcov` fails closed on a record other than `TN:` outside an `SF` ... `end_of_record` block, a nested `SF`, a missing final `end_of_record`, an empty `SF` path, or a non-positive `DA` line or negative / non-integer hit count.
  - It also fails closed on any line that is neither blank nor `TAG:value` / `end_of_record`, invalid UTF-8, NUL or no `SF` record.
  - `coverage_py` fails closed on an unsupported `meta.format`, a missing or empty `files` object, non-list or non-positive-integer `executed_lines` / `missing_lines`, or a line listed as both.
- **`cobertura`** (Cobertura XML, `.xml`: `gcovr --cobertura`, coverage.py `coverage xml`, JVM / .NET tools) and **`jacoco`** (JaCoCo XML 1.1, `.xml`: `jacoco:report`, Gradle `jacocoTestReport`) run on `code_health`, `property_test` and `custom` hooks.
  - Both recompute every metric from the per-line records, ignoring their own `line-rate` / `lines-covered` / `<counter>` totals.
  - Each accepts only its own root (`<coverage>` / `<report>`) and DOCTYPE (`<!DOCTYPE coverage ...>` / `<!DOCTYPE report ...>`, no internal subset, DTD never read). It fails closed on any other DOCTYPE, an entity or notation declaration, an external or undeclared entity reference, malformed XML or an unknown encoding.
  - `cobertura` merges every `<line number hits>` of each `<class filename>` into `file_count`, `line_count`, `covered_line_count` and `line_coverage`. gcovr repeats them under `<methods>`, classes of one file merge, and a line is covered when any record hits it.
  - It fails closed on no `<class>`, a missing or blank `filename`, a non-positive `number` or a non-integer `hits`.
  - A relative `filename` is keyed below the single non-blank `<sources><source>` root (an absolute one or one without roots as is). With two or more roots it is ambiguous: the report keeps its metrics but no per-file line data, and a bounded `min_changed_line_coverage` fails closed (`invalid`).
  - `jacoco` walks `<package name>` / `<sourcefile name>` / `<line nr mi ci mb cb>` at any `<group>` depth, and a line repeated across groups counts once. A line is executable when `mi + ci > 0` and covered when `ci > 0`.
  - It gives `file_count`, `line_count`, `covered_line_count`, `line_coverage`, `branch_count` (`mb + cb`), `covered_branch_count` and `branch_coverage` (`null` without branches).
  - It fails closed on no `<sourcefile>`, a nameless package, a blank sourcefile name, a non-positive `nr` or a non-integer count.
  - JaCoCo names files relative to their package rather than the Repository, so `jacoco` publishes `min_line_coverage` and `min_branch_coverage` (default `null`) but no `min_changed_line_coverage`.
- `lcov`, `coverage_py` and `cobertura` also publish `min_changed_line_coverage` (default `null`). Unbounded, no diff runs and the three metrics below stay `null`.
  - Bounded, the host gate diffs the checkout from `merge-base(<base>, HEAD)` to the working tree. `<base>` is `harness check --run-hooks --base <ref>`'s or Mechanical Verification's PR base, and `HEAD` without one.
  - `-U0`, no renames, added / modified lines, an untracked file counting as wholly changed, intersected with the report's line data.
  - `changed_coverable_line_count` (changed lines the report instruments), `changed_covered_line_count` (those it hits) and `changed_line_coverage` (`100 * covered / coverable`, `100` when nothing coverable changed, so a docs-only diff passes).
  - Uncovered changed lines are the findings (rule `uncovered_changed_line`, level `warning`, sorted by path then line).
  - Report paths map to Repository-relative ones: relative paths are normalized (`./` stripped, any `..` never maps), and absolute ones must lie under the checkout root (as given or realpath'd). `.git/` and `.factonio/` never map.
  - A report with no file mapping into the Repository fails closed (`invalid`). Container-absolute paths never map, so `devcontainer` hooks must emit relative paths (e.g. coverage.py `relative_files = true`).
  - A diff that cannot be computed (bad base, git error or timeout) fails the hook with `error_code` `diff_unavailable`.
- **`flag_audit`** (feature-flag audit report, `.json`) runs only on `flag_audit` hooks, which need a schema-v4 harness.json, so a schema-v3 harness cannot use it. Strictly UTF-8: UTF-16 / UTF-32 fail closed.
  - A JSON object with the integer `schema_version: 1`, a required `flags` list and a required `undeclared_references` list.
  - Each flag has a non-blank `key` (unique) and a `status` (`active`, `permanent`, `stale` or `expired`). Optional: `owner` (string), `expires_at` (`YYYY-MM-DD`), `references_count` (integer >= 0), and `has_default`, `tested_on` and `tested_off` (booleans).
  - Each undeclared reference is `{key, file, line?}` (`line` a positive integer).
  - An optional `dynamic_references` list (absent counts as empty) names lookups whose key the scanner could not resolve, each `{file, line?, expression?}` with a NUL-free `expression`.
  - Its `file` is a relative path: no leading `/` or `\`, drive prefix, `..` segment or control character.
  - `as_of` (`YYYY-MM-DD`) is required whenever a flag declares `expires_at`.
  - Recomputed metrics: `flag_count`, `undeclared` (undeclared references) and `dynamic` (dynamic references).
  - `stale`: flags whose status is `stale` / `expired` or whose `expires_at` precedes `as_of`, while still referenced, i.e. `references_count` absent or positive.
  - `missing_owner` (absent or blank `owner`), `missing_default` (`has_default` not `true`) and `untested_branches` (`active` / `permanent` flags without both `tested_on: true` and `tested_off: true`).
  - `unreferenced`: flags of any status with `references_count: 0`. An absent count is not unreferenced.
  - Each counted item is a finding. `undeclared_flag` (with `path` / `line`), `stale_flag`, `missing_owner` and `missing_default` are level `error`.
  - `untested_branch`, `unreferenced_flag` and `dynamic_flag` (with `path` / `line`) are level `warning`. The `unreferenced_flag` message tells a live `active` / `permanent` flag that is never referenced from a retired `stale` / `expired` one to remove from the registry.
  - Defaults: `max_undeclared: 0`, `max_stale: 0`, `max_missing_owner: 0`, `max_missing_default: 0` and `max_untested_branches: null` (unbounded).
  - `max_dynamic` and `max_unreferenced` are opt-in: unbounded and absent from the canonical `report` (so existing approval digests are unchanged) unless set to a number. Once committed, removing, unbounding or raising one is gate loosening.
  - Unknown keys are ignored. A wrong type, an explicit `null` on a known optional field, a duplicate flag `key`, an unknown status, or a date that is not a valid `YYYY-MM-DD` calendar date fails closed.
- **`otel_traces`** (OTLP/JSON traces, `.json` / `.jsonl`) runs on `o11y_check` hooks only, which need a schema-v4 harness.json. It reads one `ExportTraceServiceRequest` (`{"resourceSpans": [...]}`), or JSONL with one request per non-blank line (the OpenTelemetry Collector `file` exporter format).
  - Metrics span the whole report: `spans`, `traces` (distinct trace ids), `error_spans` (`status.code` `2` / `STATUS_CODE_ERROR`) and `orphan_spans`.
  - An orphan has a non-empty `parentSpanId` naming no span of the same trace anywhere in the report, so a parent exported on a later line is no orphan.
  - `duration_ms` is the longest span and `p95_duration_ms` the nearest rank (sorted durations at index `ceil(0.95 * n) - 1`). Both are `null` without spans.
  - Error and orphan spans are the findings (rules `error_span` / `orphan_span`, level `error`, message: the span name).
  - Ids are hex (32 / 16 chars, any case) or protobuf-JSON base64 (24 / 12 chars) and compare as bytes. Timestamps are JSON integers or decimal strings, and omitted protobuf-JSON fields take their defaults.
  - Defaults: `min_spans: 1`, `max_error_spans: 0`, `max_orphan_spans: 0`, and `max_p95_duration_ms` and `max_duration_ms` unbounded.
  - It fails closed on empty, non-UTF-8 or NUL input, a non-object document or line, a missing / non-list `resourceSpans`, or legacy `instrumentationLibrarySpans` without `scopeSpans`.
  - Also on a span missing `traceId`, `spanId`, `startTimeUnixNano` or `endTimeUnixNano`, a malformed or all-zero id, a timestamp that is negative, non-integer or above `2**64 - 1`, or `end < start`.
  - Also on an unknown `status.code`, an attribute without a non-empty string `key` or object `value`, or a duplicate `(traceId, spanId)`.
  - Also on a span `events` entry that is not an object with a non-empty string `name`. An optional `timeUnixNano` follows the timestamp rules and optional `attributes` the attribute rules.
- **`required_attributes`** (only `otel_traces` opts in, any other parser rejects it): a list of 1–32 distinct non-empty printable strings of at most 128 characters. It is canonicalized sorted and carried in the canonical `report` only when declared, so every other report keeps its approval digest.
  - Each key missing from some spans (on neither the span's nor its resource's `attributes`) is one violation, `` required attribute `<key>` is missing on <m> of <n> spans ``.
  - Dropping a committed key is gate loosening, and adding one is free.
- **`required_events`** (only `otel_traces` opts in, any other parser rejects it): a list of 1–16 objects `{"name", "attributes"?}`.
  - `name` is a non-empty printable string of at most 128 characters, unique across the list. `attributes` is a list of at most 32 such strings, and duplicates are dropped.
  - It is canonicalized sorted by `name`, each entry rendered as `{"attributes": [...], "name": ...}` with sorted attributes, and carried in the canonical `report` only when declared.
  - Span events are counted per `name` across the whole report, with each event's own `attributes` (never its span's or resource's).
  - A required event absent from the report is one violation, `` required span event `<name>` is absent from the report ``.
  - Each listed attribute missing on some of its occurrences is one violation, `` required span event `<name>` attribute `<key>` is missing on <m> of <n> events ``.
  - A parser reporting no span-event data fails closed. Dropping a committed event, or a committed attribute of one, is gate loosening, and adding either is free.

### Journey contracts

The owner's latency bound for one user-visible journey ([Manual](https://factonio.omnim.ai/docs/learn/journey-contracts/)).

- Declared on a **required** `custom` hook of a **schema-v4** harness.json whose `report` uses the `journey_perf` parser and lists 1–32 `journeys`.
- [Journey contracts guide](journey-contracts.md): workflow, roles, limits and validated examples.
- No global latency default: every bound is the owner's. A Repository without `journey_perf` keeps byte-identical approval digests, receipts and verdicts.
- `hermes factonio harness journeys <repo> [--json]` lists every contract (sorted by `id`, each with its `hook`), running nothing and needing no owner approval. Exit 0 (`journeys: []` when none), or 1 with `ok: false` and `errors` when the Harness is missing or invalid.

#### Contract schema

Each journey has exactly these keys, and unknown or missing keys fail closed ([Manual](https://factonio.omnim.ai/docs/learn/journey-contracts/#contract-schema)).

- Only `proxy_of`, `target_comparison`, `production_slo` and `ceiling` are optional.

```json
{"id": "app.sidebar.cold-open", "trigger": "user opens the sidebar",
 "end_boundary": {"description": "first workstream row rendered", "signal": "sidebar.rows"},
 "scope": "proxy", "proxy_of": "Desktop sidebar cold open", "provider": "none",
 "phase": "first_useful_result", "cache": "cold", "metric": "latency", "statistic": "max", "unit": "ms",
 "target": 2000, "target_comparison": "lt",
 "workload": {"description": "seeded home", "scale": {"workstreams": 177}}, "concurrency": 1,
 "environment": "CI Linux x86_64", "samples": {"min": 5, "warmup": 1, "max_failures": 0, "timeout_ms": 10000},
 "probe": "tools/journeys/probe.py", "fixtures": ["tests/fixtures/home/**"]}
```

- `id`: `^[a-z0-9][a-z0-9._-]{0,63}$`, unique across the whole manifest. `end_boundary.signal` and `workload.scale` keys: `^[a-z0-9][a-z0-9._:-]{0,63}$`.
- Text fields: 1–256 printable single-line characters without surrounding whitespace (`ceiling.owner` 1–128).
- `scope`: `end_to_end` or `proxy`. `proxy` requires `proxy_of`, and `end_to_end` forbids `proxy_of` and a `simulated` `provider`.
- `provider`: `real`, `simulated` or `none`, `phase`: `first_useful_result` or `completion`, `cache`: `cold` or `warm`, `metric`: `latency`, `unit`: `ms`.
- `statistic`: `p50`, `p90`, `p95`, `p99` or `max`. `samples.min` must reach `ceil(1 / (1 - q))` for a percentile (`p50` 2, `p90` 10, `p95` 20, `p99` 100).
- `target` (and `samples.timeout_ms`, `ceiling.value`) is a finite number above 0. `target_comparison` is `le` (default, value <= target) or `lt` (strictly below), and the canonical form always spells it out.
- `workload.scale`: 1–16 integers from 1 to 10^9, `concurrency`: 1 to 10^6, `samples.min` 1–10000, `samples.warmup` and `samples.max_failures` 0–10000.
- `probe`: a normalized Repository-relative file path (no glob, `.`, `..`, `.git`, backslash or leading / trailing `/`), which `harness check` requires to be an existing regular file reached without any symlink.
- `fixtures`: 0–32 distinct normalized Repository-relative globs outside `.git`.
- `production_slo`: reference text, never verified. `ceiling` (`value` above `target`, `owner`, `reason`, `review_by` `YYYY-MM-DD`): an owner's dated exception.
- Any violation, a `journey_perf` report on an `optional` hook or a schema-v3 / verify.md-only Harness, or a journey id declared twice is a `harness check` `manifest_errors` entry (exit 1).
- The canonical `report` adds `journeys` (sorted by `id`, sorted keys) only for `journey_perf`, so every contract is part of the owner approval digest.
- Evidence (`.json`, at most 16 MiB): `{"schema_version": 1, "head_sha": <40 or 64 lowercase hex>, "journeys": [{"id", "scope", "phase", "cache", "concurrency", "warmup", "workload_scale": {...}, "samples": [{"outcome": "success" | "failure" | "timeout", "duration_ms": <finite >= 0>, "signal"?: <token>}]}]}`.
  - Unknown keys are ignored. Wrong types, non-finite numbers or duplicate ids fail closed (`invalid`).
- `harness check` and `harness audit` always report `gate_loosening.loosened_journeys` (`[]` when nothing is loosened, see [Journey loosening](#journey-loosening)).

#### Evidence evaluation

Factonio, never the probe, computes each verdict ([Manual](https://factonio.omnim.ai/docs/learn/journey-contracts/#evidence-evaluation)).

- Pure (`harness/journey_eval.py`), on the host UTC day.
- Before a `journey_perf` hook runs, the host resolves the checkout `HEAD` once (read-only). It passes `FACTONIO_JOURNEY_CONTRACTS` (the canonical contracts as compact, key-sorted ASCII JSON) and `FACTONIO_HEAD_SHA` (omitted outside a git checkout).
- Identical under the `host`, `mise` and `devcontainer` runners, but the container forwards the contracts only as a JSON array of objects. A report already present before the hook runs still fails `stale`.
- A sample succeeds only when its `outcome` is `success`, its `signal` equals `end_boundary.signal` and `duration_ms <= samples.timeout_ms`. Any other (a spinner under another signal included) is a failure.
- The statistic is the nearest rank (`ceil(q * n)`-th smallest, `max` the largest) of the successful samples.
- Violation codes, each failing the journey: `invalid_evidence` (unreadable / unparseable / schema), `stale_evidence` (evidence `head_sha` is not the checkout `HEAD`, or none resolves) and `missing_evidence`.
  - `evidence_mismatch`: echoed `scope`, `phase`, `cache`, `concurrency`, `warmup` or `workload_scale` differs.
  - `too_many_failures` (> `max_failures`), `insufficient_samples` (successes < `min`) and `target_missed` (per `target_comparison`: `lt` fails at the target, `le` passes).
  - `ceiling_review_overdue` (`review_by` before today) and `ceiling_horizon_exceeded` (`review_by` more than 90 days ahead) fail even a met target.
- A miss within an active ceiling (`value` compared like the target) passes with `verdict: within_ceiling`, still listed in `target_misses`.
- The hook's `report` gains `journeys`: `{as_of, head_sha, claim: "ci_reproducibility", journeys: [{id, hook, verdict: met | within_ceiling | failed, statistic, value_ms, target_ms, target_met, ceiling_ms, review_by, successes, failures, violations: [{code, message}]}], target_misses, uncontracted}`.
- Evidence ids without a contract are `uncontracted` and never gate.
- `harness check` text prints `journey <id>: <stat> <value> ms vs target <t> ms (<verdict>)` per journey and a separate `target misses:` line.
- `hermes factonio harness journeys <repo> --evidence <file> [--json]` evaluates a file (relative to the working directory, a regular file, never a final symlink, at most 16 MiB) without running anything.
- It exits 0 only when every contracted journey passes, 1 with `errors` (every violation message) otherwise, and 1 with `ok: false` and an `error` when no journey is declared.

#### Journey loosening

Every weakening of a committed journey blocks ([Manual](https://factonio.omnim.ai/docs/learn/journey-contracts/#journey-loosening)).

- `harness check --base <ref>`, `harness audit` and Mechanical Verification compare each journey committed at the base (in a valid `journey_perf` report) with the live harness, matched by `id` across hooks.
- Each weakening is `gate_loosening.loosened_journeys: [{hook, journey, reason}]` (the committed hook) plus a blocking `findings` line. Findings never echo free text such as `trigger`, `reason` or `owner`.
- **Loosening:** removing the journey or moving it to another hook, replacing its hook's contracts with invalid ones (an `optional` hook included), or declaring its id twice.
- Editing an identity field: `trigger`, `end_boundary`, `scope`, `proxy_of`, `provider`, `phase`, `cache`, `metric`, `statistic`, `unit`, `workload.description`, the `workload.scale` key set, `concurrency`, `environment`, `production_slo`, `samples.warmup` or `probe`.
- Raising `target`, `samples.max_failures` or `samples.timeout_ms`, `target_comparison` `lt` -> `le`, lowering `samples.min` or a `workload.scale` value, or dropping a `fixtures` glob.
- Adding a `ceiling`, raising its `value` or moving its `review_by` later.
- Any file matching the committed or live `probe` / `fixtures` of a committed journey added, modified, deleted or renamed (either side) since the base, committed or in the working tree (`.factonio/` included). A failed comparison (git probe error) flags every committed journey.
- **Free:** a lower `target`, `le` -> `lt`, more samples or a larger workload, fewer allowed failures or a shorter timeout, added `fixtures` globs, and a removed, lowered or earlier `ceiling`.
- Also edited `ceiling.owner` / `reason`, and a new journey or `journey_perf` hook (its files are pinned once committed).
- Mechanical Verification results (also on its setup, removed-harness and tamper paths) and `harness run-mechanical-checks` carry scrubbed `loosened_journeys` entries only when there are some, so others keep their legacy shape.
- The persisted `mechanical_verify` receipt keeps its legacy `gate_loosening` shape, and journey loosening appears there only as `findings` lines. Only an exact owner acceptance overrides it (see [Owner acceptance](#owner-acceptance)).

#### Owner acceptance

The owner, and only the owner, may accept one Change's journey loosening, bound to its exact base, head and findings.

```bash
hermes factonio harness approve <repo> --ref <full head sha> --base <ref> --accept-journey-loosening --why "<rationale>" [--allow-path <file>]... [--json]
```

- It runs only outside the `factonio` worker profile and any Kanban worker run. There it exits 1 and writes nothing.
- It reads the committed base and head Harnesses with `git show` and compares them like Mechanical Verification does on a clean checkout of the head.
- It refuses (exit 1, zero writes) a blank `--why`, an unregistered Repository, a `--ref` that is not a full commit SHA, a SHA that does not resolve, and a head without journey loosening.
- It also refuses a Change touching any file outside `.factonio/` and the base or head journeys' `probe` / `fixtures`: a product Change never accepts its own yardstick change.
  - The one exception is owner-named companion files: each repeatable `--allow-path <file>` names one exact, normalized repository-relative file (no glob, `.` / `..` segment, absolute path or trailing `/`).
  - The named set must equal the Change's files outside `.factonio/` and the journeys' `probe` / `fixtures` (`git diff base...head`). An unnamed file, or a named directory, unchanged file or yardstick path, refuses with zero writes.
  - `--allow-path` without `--accept-journey-loosening` exits 1.
- It records one reserved `journey_contract_acceptance` row (`actor` `cli`) in `trail.db`.
  - The row binds the Repository, base SHA, head SHA, the canonical journey-findings digest, the head's Harness approval digest and the rationale, plus `allowed_paths` (sorted) when files were named. A new head or base, and so any other file set, voids it.
  - It then approves the head's Harness digest.
- A repeat returns the existing row (`journey_acceptance.status: existing`) and writes no second row.
- Mechanical Verification treats the loosening as accepted only when every loosening finding is a journey finding and an active acceptance matches the Repository, base SHA, head SHA and digest exactly.
  - Its receipt then records `accepted_journey_loosening: {decision_id, findings_digest}`, keeps `gate_loosening.findings` and never earns the fast path.
  - Any other finding, another digest, base or head keeps the gate loosened.
  - The head is the checkout's live `HEAD`, read again after Doctor, hooks and read-only probes ran. A command that moves `HEAD` voids the acceptance.
  - Every journey `probe` / `fixtures` path pinned at the base, the head or live must match the head commit exactly, before and after those commands ran. A staged, unstaged or hidden edit, a missing, added or symlinked file, or a flipped exec bit voids the acceptance, and so does a comparison that cannot complete.
  - A numbered Change's base is the forge's live base. An acceptance of a stale cached `origin/<base>` never counts.
- Reuse and landing refuse a receipt with accepted loosening once its acceptance is no longer active for that head or the base moved.
- Agent tools, `factonio_log_decision`, `POST /trail/decisions`, Specification text and `spec_authorized_*` countersign rows never count. The decision name is reserved.

#### Receipt freshness

A journey receipt holds for its exact head and the base commit it was measured against, through the earliest active ceiling `review_by` (inclusive). A UTC day change alone never expires it, and without an active ceiling it has no date expiry.

- A Mechanical Verification receipt of a head whose `journey_perf` hooks were evaluated (passing or failing) also records `journey_results`, `target_misses`, `journey_as_of`, `journey_valid_through` and `journey_base_sha`.
  - `journey_results`: per journey `id`, `hook`, `verdict`, `statistic`, `value_ms`, `target_ms`, `target_met`, `ceiling_ms`, `review_by`, `successes` and `failures`, never violation text.
  - `journey_as_of` is the earliest host UTC evaluation day, and `journey_valid_through` the earliest active ceiling `review_by` (absent when none).
  - `journey_base_sha` is the exact base commit the run pinned. Journey ids that reference a holdout are recorded as distinct `[redacted]-<n>` labels.
- Receipts without journey hooks carry none of these keys and are unchanged.
- Receipt reuse (`harness/journey_receipt.py`, pure) and landing (`land-change` on every forge, local branches included) refuse a journey receipt in four cases.
  - Its `journey_valid_through` precedes today (UTC), or its `journey_as_of` is later than today.
  - Its `journey_base_sha` differs from the current base commit, or the base does not resolve.
  - Its journey fields are malformed or inconsistent. That includes a non-failed journey whose ceiling was overdue on `journey_as_of`, a ceiling not above its target, and a `target_met` / `within_ceiling` that contradicts its numbers.
  - It records a failed journey.
- The current base commit is `refs/heads/<base>` in the registered checkout for a local branch.
  - For reuse and landing of a numbered Change it is the forge's `<base>` read live (`git ls-remote origin`), so an unfetched `origin/<base>` never passes stale evidence.
- A refused reuse simply runs Mechanical Verification again. A refused landing stays refused (no countersign covers it) until Mechanical Verification is rerun for the head and records a fresh passing journey receipt.
- The check is scoped to the Change it judges.
  - A receipt row whose `evidence_json` is not a UTF-8 JSON object names no Change. It never counts as proof, never hides an older readable receipt and never blocks another Change or a legacy landing.
  - A row that names the Change and head but carries malformed or inconsistent journey fields refuses reuse and landing.
  - Landing judges the newest journey receipt of each Workstream and Unit at the head. A newer row without journey fields (a CI-blocked rerun) never hides it.

### Exclusive hooks

A hook that cannot share the machine runs alone first ([Manual](https://factonio.omnim.ai/docs/guides/fast-builds/#parallel-and-exclusive-hooks)).

- `"exclusive": true` on schema-v3+ hooks (default `false`), e.g. a heavy build or a daemon-spawning tool. Any non-boolean is a schema error, and v2 / verify.md hooks may not declare it.
- With parallel hooks (`--parallel-hooks`, `FACTONIO_PARALLEL_HOOKS=1` or Mechanical Verification), each exclusive hook runs alone first, in manifest order, then the others share the bounded pool. Without parallel hooks nothing changes.
- Exclusive means the host scheduling pool. By default every hook of every Factonio hook run sharing one root `HERMES_HOME` (Mechanical Verification, `harness check --run-hooks`), with or without parallel hooks, takes a host lock: an exclusive hook holds it alone, the others share it. A waiting exclusive hook holds off hooks that arrive after it. Lock wait never counts toward `timeout_s` or `duration_s`.
- To run a registered Repository outside that pool, list its exact approval key (one `repo:<slug>` per line) in `<root HERMES_HOME>/plugin-data/factonio/unscheduled-hooks`. Its hooks can overlap **even another Repository's exclusive hook**. They report `lock: "none"`. A Repository that declares any exclusive hook always stays in the pool, even when running a subset. This setting does not affect command approval or data-integrity locks.
- A run nested in a hook that holds the lock reuses it (`lock: "inherited"`). A hook whose lock cannot be opened or taken fails without running (`hook did not run: host hook lock unavailable: ...`).
- Each hook result carries `host`: `lock`, `lock_wait_s`, `started_at` / `ended_at`, `load_1m` (at start and end) and `cpus`. A failing hook's Mechanical Verification receipt error ends with `; host: load 1m <start>→<end> on <cpus> CPUs, <lock> lock after <wait> s wait`.
- The report keeps manifest order. `exclusive` never changes the owner approval digest, and toggling it is not gate loosening.

### Changed-files hand-off

Hooks learn which paths changed since the base ([Manual](https://factonio.omnim.ai/docs/guides/fast-builds/#changed-files-hand-off)).

- `FACTONIO_CHANGED_FILES_FILE` is set for hooks run with a base ref (`--base`, Mechanical Verification) on the `host` or `mise` runtime.
- It is the absolute path of one read-only (`0o400`) UTF-8 file, sorted, one path per line with a trailing newline (empty when nothing changed). All hooks of the run share it, and it is removed when the run ends.
- It lists paths changed since the base (committed, staged, unstaged, untracked), minus `.factonio/` and untracked files under `regenerable_dirs`.
- Never inherited from the caller's environment. Unset on `devcontainer` sessions, without a base ref, when the base does not resolve or a git probe fails, or when any path is not a single-line UTF-8 string.
- Treat an unset or unreadable variable as "run the full suite". The hand-off changes no owner approval digest.

### Flake detection

`"flake_runs": n` repeats a hook and fails on differing outcomes ([Manual](https://factonio.omnim.ai/docs/learn/testing-property-and-mutation/#flaky-and-quarantined-tests)).

- Schema-v3+ `property_test` or `custom` hooks only, an integer from 2 to 5. `null`, booleans, floats, strings and other hook kinds are schema errors, and v2 hooks may not declare it.
- The command runs up to `n` times in sequence in the same checkout, with the same base ref, changed-files list and quarantined tests. The hook `timeout` applies to each attempt, so the worst case is `n × timeout`.
- A hook with a `report` re-checks that the report path is empty before every attempt and consumes the report after it, so no attempt reads a stale one.
- Attempts compare by outcome, never output or timing: pass or fail, the report's `failures` / `errors` metrics, and an order-independent digest of every failing finding (beyond the 20 the report shows).
- The first attempt that differs from attempt 1 stops the run. The hook passes only when every attempt passed with the same outcome.
- Its result gains `flake_runs: {requested, executed, flaky, outcomes}`, one `{attempt, ok, exit_code, failures, errors}` per attempt. Hooks without `flake_runs` are unchanged.
- Declaring, editing or dropping `flake_runs` changes the owner approval digest (`hook_flake_runs`), and a run cannot drop it from an approved hook.
- Removing or lowering a committed `flake_runs` is gate loosening, adding or raising it is not.
- To make each run fast, parallelize inside the test command on one host:
  - Python: `pytest -n auto` (`pytest-xdist`).
  - JS/TS: `vitest run --pool=threads` (or `--pool=forks` for native addons).
  - Rust: `cargo nextest run` (one process per test, parallel by default).
  - Go: `go test -count=1 -p <n> ./...` (packages in parallel, `t.Parallel()` within one, `-count=1` stops a cached result replaying).

### Storage, caches and diagnostics

Checkouts sit beside the caches so installs clone instead of copying ([Manual](https://factonio.omnim.ai/docs/guides/fast-builds/#where-the-time-goes)).

- Mechanical Verification and `prove-red` clone into `<root HERMES_HOME>/plugin-data/factonio/work/` (`0700`, owner-`flock`ed run directories), Mechanical Verification reusing `mv-slots/<id>/slot-<n>/`.
- It shares a filesystem with `{cache_dir}`, so `uv`, `pnpm`, `bun` and `yarn` link or clone from their caches.
- A symlinked, foreign, group/other-accessible or unwritable `work/` (or `plugin-data/factonio/`) falls back to the system temp directory, with one warning and `checkout_root: "temp_fallback"`.
- A Mechanical Verification run with a failed required or optional hook keeps one private failure log at `<root HERMES_HOME>/plugin-data/factonio/mv-failures/<failure_log_ref>.json`.
  - The log holds the exact `head_sha` and, per failed hook, its command, exit code or timeout and complete `stdout` and `stderr`. Passing hooks add nothing.
  - The receipt and its Decision Trail row carry only the opaque `failure_log_ref` (32 hex characters). Read the log as the owner, for example `jq . <that path>`.
  - The directory is `0700` and each file `0600`. The newest 20 logs are kept, and an expired reference simply finds no file.
  - An unsafe or unwritable directory is never replaced by another location. The receipt then says `failure_log_ref: "unavailable"`, and the verification outcome is unchanged.
- `hermes factonio harness setup .` runs the owner-approved `setup_steps` once in a linked Worktree, with the registered Repository's caches, slots and runtime.
- `eval "$(hermes factonio harness env .)"` exports that approved `cache_env` for ad hoc installs, minus slotted names and `null` opt-outs.
- `hermes factonio cache status` is read-only: cache roots, `cache_env` and `deps/` logical bytes, busy slots, orphan roots and stale `work/` entries.
- Owner-only `hermes factonio cache prune --deps|--orphans|--work|--tool-caches [--dry-run]` deletes only entries it can lock without blocking.
- `hermes factonio worktrees --json` reports logical `size_bytes` / `local_bytes` / `regenerable_bytes`. `--strip-regenerable [--dry-run]` removes ignored regenerable trees from idle, unlocked linked Worktrees.
- `hermes factonio harness check <repo> --json` adds an advisory `storage` block that never changes `ok`, `valid`, `errors` or `warnings` and writes nothing to the checkout.
  - `checkout_fs_matches_cache` and `work_root_fs_matches_cache`.
  - `temp_is_memory_backed`: `tmpfs` / `ramfs` per `/proc/self/mountinfo`, `null` off Linux.
  - `cow_clone`: `supported` / `unsupported` / `cross_device` / `unknown`, from one 4 KiB probe file cloned from `{cache_dir}` into `work/` and removed (`unknown` when either is absent or unsafe).
  - `js_lockfile_packages`: keys of the root `package-lock.json` `packages`, read `O_NOFOLLOW` up to 32 MiB (larger counts as large).
  - `dep_cache_plan` (`disabled` / `planned` / `unmatched`) and `cargo_target_dir` (`shared` / `slotted` / `unset`, `null` without a root `Cargo.toml`). Both plan facts are `null` for an invalid manifest.
  - `advisories`: the codes below. Text mode prints `advisory:` lines, and `harness init --dry-run --json` reports the two Repository-file ones as `storage_advisories`.
  - `cross_fs_checkout_cache`, `work_root_fallback` and `cow_unavailable`.
  - `large_npm_repo_consider_pnpm_or_bun`: at least 1,000 packages installed with `npm ci` / `npm install`.
  - `playwright_browsers_cache_opt_in`: Playwright without `PLAYWRIGHT_BROWSERS_PATH` in `cache_env`.
- Warm-cache codes are judged against the effective `cache_env` (Stack Pack defaults minus `null` opt-outs plus manifest entries), never for an invalid manifest.
  - `setup_without_cache_env`: setup steps with an empty `cache_env`.
  - `dep_cache_opt_in`: `dep_cache` off while a Stack Pack default tree would plan, unless `cow_clone` is `unsupported` / `cross_device`.
  - `dep_cache_unmatched`: `dep_cache` on but planning no tree, or planning ambiguously.
  - `uv_cache_opt_in`: a `uv sync` / `uv pip` step without `UV_CACHE_DIR`. `uv_link_mode_clone`: such a step without `--link-mode` while `cow_clone` is `supported`.
  - `go_cache_opt_in`: a root `go.mod` without both `GOCACHE` and `GOMODCACHE`. `cargo_target_dir_opt_in`: a root `Cargo.toml` without `CARGO_TARGET_DIR`.
  - `sccache_not_wired`: a root `Cargo.toml` with `SCCACHE_DIR`, but no `build.rustc-wrapper` / `build.rustc-workspace-wrapper` in `.cargo/config.toml` or `.cargo/config`, and no `RUSTC_WRAPPER=` / `RUSTC_WORKSPACE_WRAPPER=` in a setup, hook or phase command.
  - A symlinked, unreadable, over-1-MiB or malformed cargo config is unknown and never warrants it. Root `go.mod` / `Cargo.toml` count only as regular files (never symlinks).

| Filesystem | `dep_cache` snapshots | Package-manager stores |
| --- | --- | --- |
| Linux btrfs, XFS (`reflink=1`); macOS APFS | Copy-on-write clones (`FICLONE` / `clonefile`) | Clones or hardlinks when on the `{cache_dir}` filesystem |
| Linux ext4, tmpfs, overlayfs | Bypassed (`cow_unsupported` / `cross_device`); setup runs normally | Same-filesystem hardlinks only |

Maven keeps the ambient `~/.m2` (see `jvm` above).

### Fast setup recipes

Warm-cache fragments per stack ([Manual](https://factonio.omnim.ai/docs/guides/fast-builds/#fast-setup-recipes)).

- The `Silences:` line lists the `storage.advisories` codes a recipe clears.
- `cache_env` holds only `{cache_dir}` paths, so literal knobs (`--link-mode`, the `sccache` wrapper) go in argv or committed tool config.
- `tests/test_stack_pack_contracts.py` validates every fragment and its `Silences:` line against a matching Repository fixture.

#### Python (`uv`)

```json
{
  "setup_steps": [{"cwd": ".", "argv": ["uv", "sync", "--frozen", "--link-mode=clone"]}],
  "cache_env": {"UV_CACHE_DIR": "{cache_dir}/uv"}
}
```

Silences: `setup_without_cache_env`, `uv_cache_opt_in`, `uv_link_mode_clone`.

- `--link-mode=clone` makes `uv` clone packages copy-on-write from the shared `UV_CACHE_DIR` into `.venv`, so a warm `uv sync` copies almost nothing.
- Declare no `dep_cache` tree. A virtualenv (`.venv`, `venv`, `__pypackages__`) embeds absolute interpreter and checkout paths, and validation rejects it as a tree `dir`.

#### JS/TS (`bun` or `pnpm`)

```json
{
  "setup_steps": [{"cwd": ".", "argv": ["bun", "install", "--frozen-lockfile"]}],
  "cache_env": {"BUN_INSTALL_CACHE_DIR": "{cache_dir}/bun"},
  "dep_cache": {}
}
```

Silences: `setup_without_cache_env`, `dep_cache_opt_in`.

- `dep_cache: {}` selects the `js_ts` default `bun install --frozen-lockfile` -> `node_modules` tree. A hit clones the sealed `node_modules` (relative `.bin` symlinks only) copy-on-write and skips the install.

```json
{
  "setup_steps": [{"cwd": ".", "argv": ["pnpm", "install", "--frozen-lockfile", "--prefer-offline"]}],
  "cache_env": {"PNPM_STORE_DIR": "{cache_dir}/pnpm-store", "PNPM_CONFIG_STORE_DIR": "{cache_dir}/pnpm-store",
                "NPM_CONFIG_STORE_DIR": "{cache_dir}/pnpm-store"}
}
```

Silences: `setup_without_cache_env`.

- Declare no `dep_cache` for `pnpm`. It writes the store path into `node_modules/.modules.yaml` and the checkout path into `node_modules/.pnpm-workspace-state-v1.json`, so every seal would refuse (`baked_path`).
- It links from the shared `{cache_dir}/pnpm-store` instead. pnpm 11+ reads `PNPM_CONFIG_STORE_DIR`, and pnpm 10 (and older npm-config-reading releases) reads `NPM_CONFIG_STORE_DIR`.
- `PNPM_STORE_DIR` keeps the `js_ts` Stack Pack default on the same store.

#### Go

```json
{
  "setup_steps": [{"cwd": ".", "argv": ["go", "mod", "vendor"]}],
  "cache_env": {"GOCACHE": "{cache_dir}/go-build", "GOMODCACHE": "{cache_dir}/go-mod"},
  "dep_cache": {}
}
```

Silences: `setup_without_cache_env`, `go_cache_opt_in`, `dep_cache_opt_in`.

- `dep_cache: {}` selects the `go` default `go mod vendor` -> `vendor` tree.
- Use it only when `vendor/` is gitignored (a tracked `vendor/` is never hydrated: `tracked_tree`), generated by that setup step, and the cache sits on a copy-on-write filesystem.
- Otherwise drop `dep_cache` and run `["go", "mod", "download"]`. `GOMODCACHE` and `GOCACHE` alone keep modules and builds warm.
- The key covers only `go.mod` / `go.sum` and the Go version. A new import from an already required module, or an edited local `replace` target, can restore a stale `vendor/`, so list explicit `trees` or leave `dep_cache` off (see `dep_cache` above).

#### Rust (`sccache`)

```json
{
  "setup_steps": [{"cwd": ".", "argv": ["cargo", "fetch", "--locked"]}],
  "cache_env": {"CARGO_TARGET_DIR": "{cache_dir}/cargo-target", "SCCACHE_DIR": "{cache_dir}/sccache"}
}
```

```toml
# .cargo/config.toml (committed)
[build]
rustc-wrapper = "sccache"
```

Silences: `setup_without_cache_env`, `cargo_target_dir_opt_in`, `sccache_not_wired`.

- `cache_env` blocks `RUSTC_WRAPPER`, so wire `sccache` outside it. Use the committed `.cargo/config.toml` above (every `cargo` call, contributors included, then needs `sccache` installed).
- Or use an `env RUSTC_WRAPPER=sccache` argv prefix on the setup steps and hook commands that compile.

## Trace export (OTLP)

Factonio's own pipeline as OpenTelemetry traces, off by default ([Manual](https://factonio.omnim.ai/docs/guides/observability-tracing/#export-factonios-own-pipeline)).

- Decision Trail (`trail.db` log) decisions, Mechanical Verification hook results and Card runs, as OTLP 1.12.0 `ExportTraceServiceRequest` documents in `http/json` encoding, with no SDK.
- Global settings in root `config.yaml` `plugins.entries.factonio.settings`, edited in the host Agent settings or with the owner-only `hermes factonio telemetry`.

| Setting | Values | Effect |
| --- | --- | --- |
| `otlp_export` | `off` (default), `file`, `http`, `both` | `off` exports nothing and creates no `traces/` file or directory; any invalid value is treated as `off` (with a warning) |
| `otlp_endpoint` | `http://` / `https://` URL with a host, optional port 1-65535 and path | Collector base URL; `/v1/traces` is appended unless the path already ends with it. User-info, query, fragment, whitespace and control characters are rejected; an invalid stored value disables the HTTP sink and is never echoed |
| `otlp_file_path` | absolute path (default `<root HERMES_HOME>/plugin-data/factonio/traces/factory-traces.jsonl`) | JSONL file sink; an invalid stored value disables the file sink |

- Each decision row actually written to `trail.db` for a Workstream (one request's run) emits one self-contained payload. An idempotent replay or an existing row emits nothing.
- So does each `kanban_task_completed`, `kanban_task_blocked` and non-clean `on_kanban_worker_exited` event of a `factonio` Card with a Workstream. A `mechanical_verify` decision carries one span per hook.
- Spans carry metadata only (ids, phases, results, model/provider, Change id, head SHA), never a decision's `why`, evidence, prompts, diffs or Card titles / bodies.
- File sink: one `\n`-terminated JSON line per payload, appended under an exclusive `flock` with `O_APPEND`. Missing parent directories are created `0700` and the file `0600`.
- A symlinked or non-regular final path component is refused (skipped with a warning), never written through.
- **HTTP sink:** `POST <traces URL>` with `Content-Type: application/json`, a 2 s timeout and no redirect following (3xx is a failure).
- It sends from one background sender thread with a bounded queue (256 payloads, overflow is dropped), and process exit waits at most 2 s.
- Failures log one rate-limited warning on the `factonio.otlp` logger and never change a command's result, exit code or output.
- **Auth headers:** only from the environment, `OTEL_EXPORTER_OTLP_TRACES_HEADERS` (wins per case-insensitive key) over `OTEL_EXPORTER_OTLP_HEADERS`. Header values are never stored, logged, printed or served.
- The format is W3C Baggage `key=value,key2=value2`: members trimmed, `;` properties ignored, values percent-decoded as UTF-8.
- A member with an invalid key, a bad percent-escape, a control character, or a reserved header (`content-type`, `content-encoding`, `content-length`, `host`, `transfer-encoding`) is dropped with a warning naming the key only.
- **Compression:** `Content-Encoding: gzip` when `OTEL_EXPORTER_OTLP_TRACES_COMPRESSION`, else `OTEL_EXPORTER_OTLP_COMPRESSION`, is `gzip`. Anything else sends uncompressed.
- `hermes factonio trail export-otlp` works whatever `otlp_export` is, and only reads `trail.db` and `kanban.db` (corrupt store: exit 1, nothing written or sent).
- Each Workstream (sorted by slug, narrowed by `--workstream` / `--repo`) becomes one byte-stable trace line, with ids matching the live export.
- The trace has a root span per Workstream, every Card (archived included) as its child, each `mechanical_verify` decision under its Card (else the root) with hook children, and decisions as span events. Blank-Workstream decisions are skipped.
- `--out PATH` atomically replaces `PATH` (`0600`, existing parent), refusing a directory or symlink target, a trailing `/` or a control character.
- `--send` (owner only) POSTs each line to the configured `otlp_endpoint` with the headers and compression above, a 10 s timeout and no redirects. It exits 1 when any POST fails or no valid endpoint is set.

## Local storage

Where Factonio keeps state ([Manual](https://factonio.omnim.ai/docs/guides/upgrade-and-uninstall/#what-stays-behind)).

- Registered Repositories in `<HERMES_HOME>/plugin-data/factonio/repos.json`, per-Workstream Specifications (`spec.md`), designs and reports under `<HERMES_HOME>/plugin-data/factonio/runs/`, the append-only Decision Trail in `<HERMES_HOME>/plugin-data/factonio/trail.db`.
- `hermes factonio add` clones a Repository (unless `--no-clone`) to `--path` or `<repos_root>/<path>`, e.g. `<repos_root>/<owner>/<name>` or `<repos_root>/group/subgroup/repo` (default `~/dev`). Build works in git Worktrees under that checkout.
- An existing `<repos_root>/<name>` checkout whose `origin` is the same Repository is reused. A path claimed by another registered Repository or occupied by an unrelated checkout fails closed.
- Derived `/v2` sidebar projections in `${XDG_CACHE_HOME:-$HOME/.cache}/factonio/projections/<home digest>/` (`0700`, one `0600` strict-JSON file per Workstream view, never under `HERMES_HOME`), so a restarted dashboard reuses every unchanged Workstream's projection. Entries are used only at the exact source, Python, store schema, store files and home they were written for. Anything else is rejected, deleted and recomputed. Delete the directory to reset it.
