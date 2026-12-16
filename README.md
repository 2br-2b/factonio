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

**[Quick Start](#quick-start)** · **[How It Works](#how-it-works)** · **[Desktop UI](#desktop-ui)** · **[Stack Support](#stack-support)** · **[Guides](#guides)** · **[Develop & Contribute](#developing-and-contributing)**

## Choose your starting point

Run Factonio with the [Quick start](#quick-start), tune cross-model Verify in [Configure phase models](#3-configure-phase-models), or develop it with [AGENTS.md](AGENTS.md). The [Manual](https://factonio.omnim.ai/docs/#start-here) has the first steps.

## How it works

A headless `factonio` worker profile runs each request through four Phases. The [Manual](https://factonio.omnim.ai/docs/learn/how-factonio-works/#the-four-phases) explains them.

![Factonio pipeline: Define, optional Design, parallel Build, isolated Code and Behavior Checks, then the exact-HEAD Merge Gate](docs/images/architecture.svg)

1. **Define** writes the Specification, the acceptance criteria and hidden test scenarios, the [Holdouts](https://factonio.omnim.ai/docs/reference/glossary/#term-holdout).
2. **Design** (optional, UI only) builds UI previews for you to approve.
3. **Build** codes each [Unit](https://factonio.omnim.ai/docs/reference/glossary/#term-unit) in parallel, each in its own git Worktree, and opens a Change (pull request, merge request or local branch).
4. **Verify** runs your Repository's own checks, then an AI Code Check and Behavior Check behind the [Information Barrier](https://factonio.omnim.ai/docs/reference/glossary/#term-information-barrier), with bounded Retries, and the Merge Gate lands only the commit that passed.

## Desktop UI

A zero-build Hermes Desktop sidebar lets you land, approve and answer a blocked Card without leaving the chat: it shows the decision the worker needs, and an answer is a draft you send yourself. It adds a `/factonio` page (Work, Ledger, Insights, Settings) and a Settings page. The [Manual](https://factonio.omnim.ai/docs/guides/desktop-ui/) tours them.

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

Set the `factonio_*` slots in `hermes model` → **Auxiliary Models**, giving Verify a model from a different vendor family than Build, then check with `hermes factonio models`. [docs/configuration.md](docs/configuration.md#phase-models) lists each slot, and the [Manual](https://factonio.omnim.ai/docs/start-here/prerequisites-and-models/#the-model-slots) explains them.

### 4. Register a Repository

```bash
hermes factonio add owner/repo                              # GitHub
hermes factonio add https://gitlab.com/group/subgroup/repo  # GitLab
hermes factonio add --local --path ~/src/app                # local Git checkout
```

Then ask your Hermes chat session to onboard `owner/repo` and build a feature on it. Edit settings anytime with `hermes factonio update`, as [docs/configuration.md](docs/configuration.md) describes.

## Stack support

Python, JavaScript/TypeScript, Go and Rust are first-class stacks with starter checks for each. Other stacks adopt the checks a Repository already has. [docs/stack-support.md](docs/stack-support.md#stack-support-matrix) has the full matrix, and the [Manual](https://factonio.omnim.ai/docs/reference/stack-support-matrix/) explains it.

## Guides

These files hold the reference. The [Manual](https://factonio.omnim.ai/docs/#how-the-manual-is-organized) explains the concepts.

- [Pipeline](docs/pipeline.md): Phases, Verify, Retries, publishing, [Verification Panels](https://factonio.omnim.ai/docs/reference/glossary/#term-verification-panel), [Arena](https://factonio.omnim.ai/docs/reference/glossary/#term-arena), Formal Backends
- [Configuration](docs/configuration.md): phase models, Repository settings, Harness, Stack Packs, Env Runners
- [CLI, tools and API](docs/cli-and-tools.md): every subcommand, agent tool, skill and HTTP route
- [Compatibility](docs/compatibility.md): canonical names and historical read compatibility
- [Journey contracts](docs/journey-contracts.md)
- [ARCHITECTURE.md](docs/ARCHITECTURE.md), [SECURITY.md](SECURITY.md), [THREAT_MODEL.md](docs/THREAT_MODEL.md), [AGENTS.md](AGENTS.md)

## Security, permissions, and local storage

Factonio runs with your OS user's permissions and calls `git`, `gh` or `glab`, your Repositories' own commands, and `claude` only for opt-in Claude Design. `hermes factonio init` creates a separate `factonio` worker profile with `approvals.mode: off`, only `--apply-config` writes the root Kanban settings, and state lives in `<HERMES_HOME>/plugin-data/factonio/` (`repos.json`, `runs/`, `trail.db`). [SECURITY.md](SECURITY.md) holds the trust model, the hook reports and how to report a vulnerability, and the [Manual](https://factonio.omnim.ai/docs/learn/safety-gates-and-threat-model/) explains each gate.

## Developing and contributing

Start with the [goals and non-goals](docs/PRODUCT.md).

```bash
git clone git@github.com:omnim-ai/factonio.git
cd factonio
ln -sfn "$PWD" "${HERMES_HOME:-$HOME/.hermes}/plugins/factonio"
hermes plugins enable factonio
python3 tools/run_tests.py
```

Use `python3 tools/run_tests.py --full` for exhaustive Python coverage, including large history fixtures and subprocess controls. In GitHub Actions, dispatch **CI** with `full_suite` enabled to also collect cold and history benchmark reports. This does not publish a release. Only the owner publishes, by dispatching **Release** with a version as described in [Releasing](docs/releasing.md). Missing samples and incorrect results fail the run. Elapsed times are advisory.

The full suite needs a Hermes Agent checkout and Node 22.15+, and every test runs in an isolated temporary `HERMES_HOME`, never your real `~/.hermes`. **[AGENTS.md](AGENTS.md)** lists every check, such as `bun run desktop:*` for the Desktop source in `src/desktop/`. Run `python3 tools/capture_readme_media.py --capture` to refresh the README media. See **[GitHub Releases](https://github.com/omnim-ai/factonio/releases)** for release history.

## Acknowledgments

Special thanks to **Lauren Tan ([@poteto](https://x.com/poteto))** and **[pstack](https://github.com/cursor/plugins/tree/main/pstack)** (MIT License), whose patterns shape Factonio's phase skills, from Attack the Premise and `inconclusive` Verdicts to `show-me-your-work`, `ketchup`, `/correct`, `worktree-audit.sh` and side-effect liveness. [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) lists each adapted pattern and reproduces pstack's license.

## Setting this up for your team

Factonio is free and MIT-licensed. For help deploying a software factory in your team's Repositories or tuning the pipeline, reach out at [tony@omnim.ai](mailto:tony@omnim.ai) or connect on [LinkedIn](https://www.linkedin.com/in/antolourenco).

## Affiliation and trademarks

Factonio is an **independent open-source project by [Omnim AI](https://github.com/omnim-ai)**. It is built for compatibility with [Hermes Agent](https://github.com/NousResearch/hermes-agent) and is not officially affiliated with, endorsed by, or sponsored by Nous Research.

## License

Licensed under the [MIT License](LICENSE).
