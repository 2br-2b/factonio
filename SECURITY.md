# Security policy

## Reporting a vulnerability

Report security vulnerabilities privately through GitHub's **[Report a vulnerability](https://github.com/omnim-ai/factonio/security/advisories/new)** form on this Repository. Do not open a public issue or pull request.

Include:

- A description of the vulnerability and the affected component
- Steps to reproduce or a minimal proof of concept
- Impact assessment (e.g., unintended Repository write, credential exposure, [Information Barrier](https://factonio.omnim.ai/docs/reference/glossary/#term-information-barrier) bypass, or XSS in Desktop UI)

You will receive a response on the advisory, so the fix can be coordinated before public disclosure. Reporters are credited in the advisory unless they ask to stay anonymous.

Security issues in Hermes Agent itself belong in [NousResearch/hermes-agent/security](https://github.com/NousResearch/hermes-agent/security).

## Supported versions

Fixes go to `main` and the latest release. Older versions get no backports, so update your installed plugin with `hermes plugins update factonio`.

## Scope

In scope:

- Plugin runtime and orchestration (`src/factonio/__init__.py`, `src/factonio/entrypoints/agent_tools.py`, `src/factonio/entrypoints/commands.py`, `src/factonio/config/config.py`, `src/factonio/orchestrator/`, `src/factonio/setup/profile_setup.py`, `src/factonio/repos/`, `src/factonio/runtime/watchdog.py`, `metrics.py`) and the forge adapters (`src/factonio/foundation/ports.py`, `src/factonio/foundation/registries.py`, `src/factonio/adapters/forges/`)
- Bundled phase skills (`skills/*/SKILL.md`)
- Dashboard FastAPI router (`dashboard/plugin_api.py`)
- Hermes Desktop UI module (`desktop/plugin.js`)

## Trust and security model

Factonio runs autonomous code generation and forge Change workflows (GitHub pull requests, GitLab merge requests or local branches) on your machine. [THREAT_MODEL.md](docs/THREAT_MODEL.md) maps each asset, trust boundary and control to the files that enforce it, and the [Manual](https://factonio.omnim.ai/docs/learn/safety-gates-and-threat-model/) explains the gates.

- **Dedicated headless worker profile (`factonio`).** `hermes factonio init` configures the `factonio` profile with `approvals.mode: off`, so Kanban workers run tests, `git`, `gh` and `glab` without prompts. Workers run with your OS user's permissions and `gh` / `glab` tokens. Register only Repositories you trust autonomous workers to edit, test and open Changes against.
- **Subprocesses and Env Runners.** Factonio runs `git`, `gh`, `glab`, your Repositories' own commands, and the `claude` CLI only with `design_provider: claude-design`. It never reads vendor credential stores such as `~/.claude/`.
  - Opt-in `mise` / `devcontainer` Env Runners run only Harness commands. Gates, owner approval and LLM sessions stay on the host, and a `devcontainer.json` declaring `initializeCommand` is refused before anything spawns.
- **Repository merge policy and exact-HEAD gate.** New Repositories use `merge_policy: ask` (`default_merge_policy: ask`): the orchestrator presents the verified Change and waits for your merge approval. With `merge_policy: auto` (globally, or per Repository via `hermes factonio update <repo> --merge-policy auto`), the [Merge Gate](https://factonio.omnim.ai/docs/reference/glossary/#term-merge-gate) lands only when forge CI, the Code Check and the Behavior Check pass and the live `head_sha` equals the verified SHA. It also blocks under `human_approval` on GitHub `REVIEW_REQUIRED` or a green-CI `BLOCKED` state, and on a GitLab merge request that still needs approvals or has unresolved discussions.
  - GitHub's opt-in `allow_patch_continuity` (`--allow-patch-continuity`) lands a moved head only when `git patch-id --stable` proves it rebase-equivalent to the verified commit. The landed SHA is then not the verified SHA.
  - `factonio_land_change` passes the Repository's `merge_method` (`squash` | `merge` | `rebase`, else `default_merge_method`, else `squash`) to `gh pr merge --match-head-commit`, to the GitLab merge API with `sha=<expected_head_sha>`, or to a local exact-HEAD merge.
  - An invalid merge method refuses the landing before any forge call. Its refused trail row records `evidence.method` as `null`, never the raw input.
- **Repository publish policy and exact-SHA publish gate.** New Repositories use `publish_policy: ask` (`default_publish_policy: ask`): Build and Verify stay on local branches, and workers are told never to run `git push`, `gh pr create` or `glab mr create`. Code reaches the forge only through the `publish_change` gate (`factonio_publish_change` / `hermes factonio publish-change`) after a human approves, while `publish_policy: auto` (globally, or per Repository via `hermes factonio update <repo> --publish-policy auto`) lets Build workers push and open Changes. The policy is a worker instruction plus a gate, not an OS sandbox, so keep branch protection on, and publishing never bypasses forge CI, `factonio_change_gate` or `merge_policy`.
  - `publish_change` fails closed before any remote call on invalid input, an unregistered Repository, a missing checkout, an unknown remote, `branch == base`, or drift between `refs/heads/<branch>` and the full `expected_head_sha`.
  - It pushes exactly `<expected_head_sha>:refs/heads/<branch>`, never the moving branch name. A GitHub PR body goes through a temporary `--body-file` and a GitLab MR body on `glab`'s stdin, never through a shell or argv.
  - It reports `published` only after a live readback of the Change's head and base, and records every attempt in `trail.db`.
- **Fail-closed forge registration.** Every Repository persists an explicit `forge` (`github`, `gitlab` or `local`), inferred from `github.com` / `gitlab.com` URLs and local specs. A self-hosted URL or `--host` without `--forge` is refused before any write, so no request goes to a guessed forge. `glab` always runs as an argv list with `GITLAB_HOST` pinned to the registered host, so an ambient `GITLAB_HOST` cannot redirect it.
- **Local forge landing.** A `local` Repository has no remote, so publishing is refused. `factonio_land_change` lands a branch onto the default branch only from a clean, non-diverged checkout whose `refs/heads/<branch>` equals the verified `expected_head_sha` that passed local verification, and otherwise fails closed with no partial state. `hermes factonio doctor` checks `gh` only when a GitHub Repository is registered (or none is), and `glab` when a GitLab one is.
- **Kanban completion isolation.** Only `github.com` Repositories hand Hermes Kanban a GitHub completion contract. GitLab, GitHub Enterprise and `local` [Cards](https://factonio.omnim.ai/docs/reference/glossary/#term-card) complete as `local-only`, so Kanban's GitHub-only checker never runs on them and Factonio's Merge Gate owns their CI gating.
- **Collision-safe Repository registration.** `factonio_add_repo` / `hermes factonio add` without `--path` clones into `<repos_root>/<path>` (e.g. `<repos_root>/<owner>/<name>`), so `org-a/app` and `org-b/app` never share a checkout. It reuses an existing registration of the same Repository, or a `<repos_root>/<name>` checkout whose `origin` already is that `owner/repo`. Registration fails closed before any clone or registry write when the target path, the slug or a chosen checkout's GitHub `origin` belongs to another Repository, or when the path holds an unrelated checkout or file.
- **Mechanical Verification and CI pre-gate.** Before any AI Verify Card runs, Factonio runs the Repository's own `.factonio/` [Harness](https://factonio.omnim.ai/docs/reference/glossary/#term-harness) Doctor commands, hooks and Formal Check models locally as the OS user, so register only Repositories whose Harness commands you trust. They run in a throwaway private alternates-backed clone at the exact `head_sha`, never read a file under `holdout/` and never write the registered checkout's `.git/`. `gate_verify_on_ci` (`auto` | `always` | `never`) only decides whether green remote CI is required before AI Verify Cards, and never relaxes the Merge Gate's exact-HEAD CI requirement.
  - The `mechanical_verify` receipt in `trail.db` is barrier-safe: opaque `scenario-NN` labels, with no hidden paths, file names, source or scenario prose.
  - Opt-in hook reports are parsed on the host and fail closed. The built-in report parsers are `sarif`, `mutation_v2`, `code_health`, `junit`, `lcov`, `coverage_py`, `flag_audit`, `otel_traces`, `cobertura`, `jacoco` and `journey_perf`.
- **Forge branch protection.** Always enable branch protection on `main` of each target Repository (GitHub branch protection or Rulesets, GitLab protected branches), requiring status checks, human reviews or both. The forge then enforces merge rules independently of Factonio.
- **Holdout Information Barrier.** Factonio keeps `holdout/` from Build and Code Check by prompt and workspace isolation, not by an OS-level sandbox. A worker on the same OS user account could traverse the filesystem if prompted adversarially. Treat [Holdout](https://factonio.omnim.ai/docs/reference/glossary/#term-holdout) isolation as an anti-bias and anti-overfitting safeguard, not a hard security sandbox.
- **Local Dashboard API and Desktop UI.** `/api/plugins/factonio/*` runs inside Hermes Desktop's local dashboard server. It persists Repository settings to `<HERMES_HOME>/plugin-data/factonio/repos.json` through strict field allow-lists that reject unknown keys, invalid branch names and non-positive integers. `desktop/plugin.js` opens only external Change URLs that start with `https://`.
