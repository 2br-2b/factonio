<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/banner.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/images/banner-light.svg">
    <img src="docs/images/banner.svg" width="100%" alt="Factonio, an Omnim project: a pure-Hermes software factory that takes a GitHub issue to a merged pull request">
  </picture>
</p>

Anyone can generate code. Well-engineered code takes discipline.

Coding agents open pull requests fast, then leave your team to clean up broken edge cases, weakened tests and self-approved diffs.

**Factonio is an open-source Hermes Agent plugin that turns a feature request into a tested pull request for any GitHub, GitLab or local Git repository.**

[Website](https://factonio.omnim.ai/) · [Manual](https://factonio.omnim.ai/docs/)

![Animated walkthrough: live Define, inline Design approval, parallel Build, a Behavior Check catch, a bounded Retry, Verify pass and Land in the sidebar](docs/images/demo-workflow.gif)

[![CI](https://github.com/omnim-ai/factonio/actions/workflows/ci.yml/badge.svg)](https://github.com/omnim-ai/factonio/actions/workflows/ci.yml)
[![Hermes Upstream](https://github.com/omnim-ai/factonio/actions/workflows/hermes-upstream.yml/badge.svg)](https://github.com/omnim-ai/factonio/actions/workflows/hermes-upstream.yml)
[![MIT License](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

**[Quick Start](#quick-start)** · **[How It Works](#how-it-works)** · **[Desktop UI](#desktop-ui)** · **[Stack Support](#stack-support-matrix)** · **[Guides](#guides)** · **[Develop & Contribute](#developing-and-contributing)**

## Choose your starting point

Run Factonio with the [Quick start](#quick-start), tune cross-model Verify in [Configure phase models](#3-configure-phase-models), or develop it with [AGENTS.md](AGENTS.md). The [Manual](https://factonio.omnim.ai/docs/#start-here) has the first steps.

## How it works

A headless `factonio` worker profile runs each request through four Phases. The [Manual](https://factonio.omnim.ai/docs/learn/how-factonio-works/#the-four-phases) explains them.

![Factonio pipeline: Define, optional Design, parallel Build, isolated Code and Behavior Checks, then the exact-HEAD Merge Gate](docs/images/architecture.svg)

1. **Define** writes the Specification `spec.md`, the Acceptance Contract `acceptance.md` and hidden test scenarios, the [Holdouts](https://factonio.omnim.ai/docs/reference/glossary/#term-holdout).
2. **Design** (optional, UI only) builds pure-Hermes previews, or opts in to Claude Design.
3. **Build** runs each [Unit](https://factonio.omnim.ai/docs/reference/glossary/#term-unit) as a `[build]` Card in a parallel git Worktree and opens a Change (pull request, merge request or local branch).
4. **Verify** first runs Mechanical Verification (Harness + Formal Check) on the exact `head_sha`, records a `mechanical_verify` receipt and fails fast before any AI check. Then `gate_verify_on_ci` (`auto`, `always`, `never`) sets a CI pre-gate, a Code Check and a Behavior Check run in parallel behind the [Information Barrier](https://factonio.omnim.ai/docs/reference/glossary/#term-information-barrier) with bounded Retries, and the Merge Gate lands only that `head_sha`.

## Desktop UI

A zero-build Hermes Desktop sidebar lets you land, approve and reply without leaving the chat. It adds a `/factonio` page (Work, Ledger, Insights, Settings) and a Settings page. The [Manual](https://factonio.omnim.ai/docs/guides/desktop-ui/) tours them.

## Quick start

[Quick start](https://factonio.omnim.ai/docs/start-here/quick-start/) · [Prerequisites](https://factonio.omnim.ai/docs/start-here/prerequisites-and-models/) · [Install](https://factonio.omnim.ai/docs/start-here/quick-start/#install-factonio) · [Model slots](https://factonio.omnim.ai/docs/start-here/prerequisites-and-models/#the-model-slots) · [Register](https://factonio.omnim.ai/docs/cookbooks/onboard-existing-repo/#register-the-repository)

### Prerequisites

- [Hermes Agent](https://github.com/NousResearch/hermes-agent) installed and configured
- `git`, plus an authenticated `gh` (GitHub) or `glab` (GitLab). A local Repository needs only `git`
- Optional: the `claude` CLI, only for opt-in `design_provider: claude-design`
- Linux or macOS; Windows only via WSL2, with Hermes home and Repositories on the Linux filesystem (e.g. under `~/`), not `/mnt/c/`. Native Windows is unsupported

### 1. Install and enable the plugin

```bash
hermes plugins install https://github.com/omnim-ai/factonio
hermes plugins enable factonio
```

In Hermes Desktop, toggle **Factonio** on under **Capabilities → Plugins** to enable the dashboard, sidebar tab, Settings page and status bar pill.

### 2. Initialize the headless worker profile

```bash
hermes factonio init --apply-config
hermes factonio doctor
```

### 3. Configure phase models

| Slot | Phase |
|---|---|
| `factonio_define` | Define |
| `factonio_design` | Design (optional) |
| `factonio_build` | Build |
| `factonio_verify` | Verify: use a **different vendor family from Build** |
| `factonio_watchdog` | Stall triage (optional) |
| `factonio_summary` | Plain-English summaries (opt-in) |

Set them in `hermes model` → **Auxiliary Models**, then check with `hermes factonio models`.

### 4. Register a Repository

```bash
hermes factonio add owner/repo                              # GitHub
hermes factonio add https://gitlab.com/group/subgroup/repo  # GitLab
hermes factonio add --local --path ~/src/app                # local Git checkout
```

Then ask your Hermes chat session to onboard `owner/repo` and build a feature on it. Edit settings anytime with `hermes factonio update`, as [docs/configuration.md](docs/configuration.md) describes.

## Stack Support Matrix

The [Manual](https://factonio.omnim.ai/docs/reference/stack-support-matrix/#the-first-class-stacks) renders this table.

| Capability | Python (`python`) | JS/TS (`js_ts`) | Go (`go`) | Rust (`rust`) |
|-|-|-|-|-|
| Lint & Types (SARIF) — `static_check` | `ruff`, `mypy` | `oxlint`, `tsrs` | `golangci-lint`, `go-vet` | `cargo-clippy`, `clippy-sarif` |
| Tests & Coverage (`junit` / `lcov` / `coverage_py`) — `custom` | `pytest`, `coverage-py` | `vitest`, `bun-test` | `gotestsum`, `gcov2lcov` | `cargo-llvm-cov` |
| Dependency Rules — `architecture` | `python-ast-invariants`, `import-linter` | `dependency-cruiser` | `depguard` | `cargo-deny`, `rust-workspace` |
| Code Health / CRAP (no forced DRY) — `code_health` | `ruff` | `oxlint` | `gocyclo` | `cargo-clippy` |
| Property Tests — `property_test` | `hypothesis` | `fast-check` | `go-fuzz` | `proptest` |
| Mutation — `mutation` | `mutmut` | `stryker` | `gremlins` | `cargo-mutants` |
| Fast Setup & CoW Caches ([recipes](docs/configuration.md#fast-setup-recipes)) | uv clone | bun CoW | Go caches | sccache |
| Formal Trace Starters | `--stack python` | `--stack js_ts` | `--stack go` | `--stack rust` |
| O11y Tracing — `o11y_check` | `opentelemetry-python`, `otel_traces`, `--stack python` | `opentelemetry-js`, `otel_traces`, `--stack js_ts` | `opentelemetry-go`, `otel_traces`, `--stack go` | `opentelemetry-rust`, `otel_traces`, `--stack rust` |
| Feature Flag Signals (`flag_audit`) | `openfeature`, `launchdarkly`, `unleash`, `flagsmith`, `growthbook` | `openfeature`, `launchdarkly`, `unleash`, `flagsmith`, `growthbook` | `openfeature`, `launchdarkly`, `unleash`, `flagsmith`, `growthbook` | `openfeature`, `launchdarkly`, `unleash`, `flagsmith` |

**Adopt-First fallback:** `cpp`, `dotnet`, `elixir`, `generic`, `jvm`, `php`, `ruby` adopt your checks ([Stack Packs](docs/configuration.md#stack-packs)).

## Guides

These files hold the reference. The [Manual](https://factonio.omnim.ai/docs/#how-the-manual-is-organized) explains the concepts.

- [Pipeline](docs/pipeline.md): Phases, Verify, Retries, publishing, [Verification Panels](https://factonio.omnim.ai/docs/reference/glossary/#term-verification-panel), [Arena](https://factonio.omnim.ai/docs/reference/glossary/#term-arena), Formal Backends
- [Configuration](docs/configuration.md): phase models, Repository settings, Harness, Stack Packs, Env Runners
- [CLI, tools and API](docs/cli-and-tools.md): every subcommand, agent tool, skill and HTTP route
- [Compatibility](docs/compatibility.md): canonical names and historical read compatibility
- [ARCHITECTURE.md](docs/ARCHITECTURE.md), [SECURITY.md](SECURITY.md), [THREAT_MODEL.md](docs/THREAT_MODEL.md), [AGENTS.md](AGENTS.md)

## Security, permissions, and local storage

Factonio runs with your OS user's permissions. [SECURITY.md](SECURITY.md) holds the trust model and how to report a vulnerability, and the [Manual](https://factonio.omnim.ai/docs/learn/safety-gates-and-threat-model/) explains each gate.

- **Subprocesses:** `git`, `gh`, `glab` (pinned via `GITLAB_HOST`), your Repositories' own commands, and the `claude` CLI only with `design_provider: claude-design`. It never reads `~/.claude/`.
- **Env Runners:** opt-in `mise` / `devcontainer` runtimes run only Harness commands. Gates and LLM sessions stay on the host, and `initializeCommand` is refused.
- **Hook reports:** opt-in `sarif`, `mutation_v2`, `code_health`, `junit`, `lcov`, `coverage_py`, `flag_audit`, `otel_traces`, `cobertura`, `jacoco`, `journey_perf`: host-only, fail closed.
- **Formal backends:** `quint` by default, or opt-in `tlc`. Neither writes the checkout.
- **Forge operations:** `gh` / `glab` push, open, close and merge Changes per `publish_policy` / `merge_policy`, both `ask` by default.
- **Worker profile:** `hermes factonio init` creates a separate `factonio` profile with `approvals.mode: off`.
- **Root config:** Kanban settings are written only with `--apply-config`.
- **Local storage:** `<HERMES_HOME>/plugin-data/factonio/` holds `repos.json`, `runs/` and `trail.db`.

## Developing and contributing

Start with the [goals and non-goals](docs/PRODUCT.md).

```bash
git clone git@github.com:omnim-ai/factonio.git
cd factonio
ln -sfn "$PWD" "${HERMES_HOME:-$HOME/.hermes}/plugins/factonio"
hermes plugins enable factonio
python3 tools/run_tests.py
```

The full suite needs a Hermes Agent checkout and Node 22.15+, and every test runs in an isolated temporary `HERMES_HOME`, never your real `~/.hermes`. **[AGENTS.md](AGENTS.md)** lists every check, such as `bun run desktop:*` for the Desktop source in `src/desktop/`. Run `python3 tools/capture_readme_media.py --capture` to refresh the README media. See **[GitHub Releases](https://github.com/omnim-ai/factonio/releases)** for release history.

## Acknowledgments

Special thanks to **Lauren Tan ([@poteto](https://x.com/poteto))** and **[pstack](https://github.com/cursor/plugins/tree/main/pstack)** (MIT License). Factonio's worker contract and phase skills adapt several pstack engineering patterns:

- **Worker execution contract:** the card's acceptance bar is the whole bar, autonomy on reversible choices, and no blocking on pre-existing base defects.
- **Define rigor:** data-shape-first design, an Architect step with two candidate shapes, empirical prototypes, a Throughput Checkpoint before the Unit DAG, and binary-search bug diagnosis.
- **Build discipline:** the Attack the Premise circuit breaker, skeptical review-thread triage with prompt-injection hygiene, comment hygiene, and a short PR briefing template.
- **Verify and Merge Gate rigor:** run-proven findings, blast-radius proof, base-vs-PR attribution, tri-state `pass`/`reject`/`inconclusive` Verdicts, the tiered Merge Gate, live merge readback, and `git patch-id` verdict continuity.
- **Observability, audit & liveness adaptations:** `show-me-your-work` (the append-only `trail.db` Decision Trail), `ketchup` (decision-ready human handoffs), `/correct` (recurring-mistake mining, enforcement ladder and prove-it-fails rule), `worktree-audit.sh` (safety-bucketed worktree audit), and side-effect liveness (Watchdog progress beyond heartbeats).
- **Stacked PR & Verification Panel adaptations:** stacked PR landing (`--onto` restacks via `factonio_restack_change`) and an opt-in multi-model Verification Panel (`rigor: high` Verify across distinct vendor families with fail-closed consensus via `factonio_evaluate_panel`).

pstack's copyright and permission notice is reproduced in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Setting this up for your team

Factonio is free and MIT-licensed. For help deploying a software factory in your team's Repositories or tuning the pipeline, reach out at [tony@omnim.ai](mailto:tony@omnim.ai) or connect on [LinkedIn](https://www.linkedin.com/in/antolourenco).

## Affiliation and trademarks

Factonio is an **independent open-source project by [Omnim AI](https://github.com/omnim-ai)**. It is built for compatibility with [Hermes Agent](https://github.com/NousResearch/hermes-agent) and is not officially affiliated with, endorsed by, or sponsored by Nous Research.

## License

Licensed under the [MIT License](LICENSE).
