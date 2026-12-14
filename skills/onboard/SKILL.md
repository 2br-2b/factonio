---
name: onboard
description: "Use in an interactive Hermes session to onboard a Repository onto Factonio Adopt-First: confirm registration and forge, inspect its own task runners, CI and gap audit, confirm the plan and gap upgrades with the owner via clarify, write a thin schema v4 `.factonio/` Harness wrapping existing commands, and guide owner approval and check. Never read Holdouts."
license: MIT
---

# Factonio Onboard

Give a Repository a thin, owner-approved `.factonio/` Harness running its trusted commands.

## When to Use

- The owner asks to onboard a Repository, `hermes factonio harness show <repo>` finds no Harness, or it is too thin to gate Changes.
- Interactive sessions only: every decision goes through `clarify`; a headless Card blocks with `needs_input`.
- Existing schema v2 or v3 Harness: the owner runs `hermes factonio harness migrate <repo>` (`--dry-run` first); continue from step 2.
- Details: [references/onboard-reference.md](references/onboard-reference.md) (`skill_view(name="factonio:onboard", file_path="references/onboard-reference.md")`).

## Information Barrier

- Read Repository files, CI configs and `.factonio/` only. Never search for, open, or reference any `holdout/` directory or other Holdouts.

## Ground Rules

- **Adopt first:** wrap the Repository's own commands (task runner targets, CI job steps, environment manager tasks) as hooks verbatim; never write new parsers, override its workflows, or invent commands it does not already run.
- **Owner approval before execution:** never run Doctor, hooks or read-only probes before the owner runs `hermes factonio harness approve <repo>`; an agent never approves on the owner's behalf.
- **Thin over clever:** one hook per existing command; no grep pipelines or wrapper scripts.
- **No gate loosening:** keep every required hook, baseline, `formal_spec`, `gap_waivers`, `sensitivity_probes` and journey of an existing Harness.
- **Journey contracts:** find existing latency expectations and probes, ask the owner in the 3b batch, never invent a target or budget (reference §8).

## Procedure

### 1. Register or Confirm the Repository

- `factonio_status` shows registration and `forge` (`github`, `gitlab` or `local`).
- Unregistered: confirm slug or URL, host and `forge` with `clarify`, then `factonio_add_repo` (self-hosted hosts need `forge`).

### 2. Inspect What the Repository Already Runs

Read, never execute:

- Task runners: `Makefile`, `justfile`, `Taskfile.yml`, `package.json` scripts, `pyproject.toml`, `tox.ini`, `noxfile.py`.
- CI: `.github/workflows/*.yml`, `.gitlab-ci.yml`; required job steps define green.
- Environment managers: `mise.toml`, `.tool-versions`, `.devcontainer/`, `.nvmrc`; guides: `AGENTS.md`, `CONTRIBUTING.md`.
- Read-only `hermes factonio harness audit <repo> --json` and `factonio_bootstrap_verify(action="init", repo=<repo>, dry_run=true)` to review detected stack, starters, storage advisories and `gap_report`; a Repository command beats a Stack Pack starter.

Record each candidate's command, `file:line`, hook kind and network/secret/service needs.

### 3. Confirm the Plan with `clarify`

Ask in one `clarify` call, recommended choice first:

1. `setup_steps`: argv install steps with `cwd` (e.g. `["npm", "ci"]`).
2. Required (CI-gating) vs optional (slow, flaky, networked) hooks.
3. `watched_files`: gate-defining configs (CI workflows, lint/type/coverage).
4. `cache_env` and `regenerable_dirs`: tool caches to `{cache_dir}/<name>`; build output to ignore.
5. `runtime.runner`: `host` (default); `mise` or `devcontainer` only if the Repository already uses it (a host-side `initializeCommand` is blocked).
6. Storage: `dep_cache` opt-in and each `storage_advisories` code (reference §5).

Commands that deploy, publish or need secrets never become hooks.

### 3b. Upgrade Gaps with `clarify`

Present each `gap` / `optional_only` category and each toolkit opportunity in `gap_report` through one batched `clarify` call whose choices follow its `actions` order (recommended first): adopt the existing Repository tool, scaffold the Factonio default starter, migrate to the recommended Top-4 toolkit, or record a schema-v4 `gap_waiver` with the owner's rationale; nothing in the Repository is edited without that answer. Ask both init `opt_in_opportunities`, O11y Tracing (`o11y_check`) and Feature Flags (`flag_audit`); the owner enables one via `hermes factonio update <repo> --o11y-check on` / `--flag-audit on` or the `Dashboard Repo Policy Settings`; leaving it `off` keeps the audit quiet. Details: reference §6-7.

### 4. Write the Thin v4 Harness

- `factonio_bootstrap_verify(action="init", repo=<repo>, hooks=[...])` writes `.factonio/harness.json`, `.factonio/verify.md` and the Stack Pack starter files the hooks reference (`scaffolded_files`); other referenced `.factonio/` files must exist first (`harness *-starter`) or init refuses.
- Add the confirmed fields (`schema_version: 4`): `runtime`, `setup_steps`, `watched_files`, `cache_env`, `regenerable_dirs`, `gap_waivers` (shapes: reference).
- `setup_steps` are argv lists, never shell strings; opt-in `report` gates: reference §2.
- Validate (runs nothing): `factonio_bootstrap_verify(action="check", repo=<repo>)`; fix every schema error.

### 5. Hand Off Owner Approval and Check

The owner runs:

```bash
hermes factonio harness approve <repo>
hermes factonio harness check <repo> --run-doctor --run-hooks --json
```

- Triage failing hooks with reference §4; make a hook optional only if the owner confirms via `clarify` the default branch already fails it.
- Editing executable fields invalidates approval; the owner re-runs `approve`.
- Done when `check` is `ok`, every required hook passes and the audit is clean. Report adopted hooks, gaps, waivers and pending owner steps.

## Error Handling

- **Schema v4 rejected** (older Factonio): stop and report; never drop fields or downgrade.
- **Approval mismatch:** never edit approval state; ask the owner to re-approve.
