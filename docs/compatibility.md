# Canonical names and historical read compatibility

Scope: the canonical names every live contract uses, which retired spellings are still read (read-only), and the external Hermes Kanban boundary.

**[← README](../README.md)** · [Pipeline](pipeline.md) · [Configuration](configuration.md) · [CLI, tools and API](cli-and-tools.md)

## Canonical names

Every live contract uses canonical names, and the [Manual](https://factonio.omnim.ai/docs/reference/cli/#canonical-names) lists them. The skills are `factonio:build`, `factonio:verify-code` and `factonio:verify-behavior` (`skills/build/`, `skills/verify-code/`, `skills/verify-behavior/`). A Card, one Kanban task, carries the prefix `[build]`, `[verify:code]` or `[verify:behavior]`. Build spawns are `phase="build"` / `spawn_build` in `trail.db`, and Verify phases are `verify-code` / `verify-behavior`.

## Live contracts and read-only compatibility

Live contracts take only canonical names, and retired spellings are still read but never written. The [Manual](https://factonio.omnim.ai/docs/reference/cli/#canonical-names) gives the canonical names.

- **Sole live contracts:** all 17 agent tool names (including `factonio_spawn_build`) and all 27 CLI subcommands.
  - The canonical Change surfaces, where a Change is a pull or merge request: tools `factonio_change_gate` / `factonio_land_change` / `factonio_publish_change` / `factonio_restack_change`, CLI `change-gate` / `land-change` / `publish-change` / `close-change` / `restack-change`, routes `POST /publish-change` / `POST /land-change`, and `trail.db` decisions `change_gate` / `land_change` / `publish_change` / `restack_change` / `close_change`. They replaced the pre-rename pull-request names, which have no live CLI, agent-tool or HTTP route alias.
  - The Retry limit (how often Build reruns after a rejection) `--max-retries` / `max_retries` (global `default_max_retries`) and the `factonio_build` Auxiliary Model slot.
  - The canonical `verify_code_task_id` / `verify_behavior_task_id` / `code_model` / `behavior_model` keys in `factonio_spawn_verify` results and `spawn_verify` evidence.
  - The Workstream scope (a Workstream is one delivery request) `--workstream` / `workstream`: CLI, agent tools, `?workstream=` queries, `/workstreams/{workstream}/...` paths and JSON bodies.
  - The Workstream Mode `--mode` / `mode`: `vocabulary.WORKSTREAM_MODES`, `GET /cards` `workstreams[id].mode` and `card.workstream_mode`, and `start_workstream` `evidence.mode`.
  - The retired Workstream Mode and Workstream scope inputs fail closed with no side effects. For the retired inputs the CLI rejects `--kind` / `--tenant` (non-zero exit), agent tools return `ok: false` for a `kind` / `tenant` argument, and the Dashboard API answers `422`.
  - New writes to `trail.db`, `kanban.db`, `repos.json`, `config.yaml` and HTTP responses never emit the legacy spellings. The one exception is Hermes's own `kanban.db` `tasks.tenant` column (see the External Hermes Kanban boundary below).
  - The retired `--max-fix-rounds` / `max_fix_rounds` input is refused with no write.
- **Historical read compatibility (read-only):** historical Kanban Cards (`[implement]`, `[verify:diff]`, `[verify:blackbox]`, `factonio:implement` / `factonio:verify-diff` / `factonio:verify-blackbox`) and historical `trail.db` rows are still read.
  - Those rows are `implement`, `verify-diff`, `verify-blackbox`, `spawn_implement` and `verify_diff_task_id` / `verify_blackbox_task_id`. Cards and rows alike are read, filtered, audited and counted exactly like their canonical spellings across `status`, `trail`, `trail --audit`, `metrics`, the Dashboard API and the Desktop UI.
  - A persisted `repos.json` `max_fix_rounds`, a `config.yaml` `default_max_fix_rounds` and an `auxiliary.factonio_implement` route are still read, and canonical keys win. Updating a Repository rewrites it with `max_retries` only.
  - Legacy `--phase` spellings in `models`, `eval` and `trail` still select the canonical Phase (Define, Design, Build or Verify).
  - Historical `trail.db` v1-v3 stores (Workstream column `tenant`) are read under canonical `workstream` keys by read-only queries without being migrated. They are renamed in place to `workstream` (schema v4, now v5) on their first write.
  - Historical `start_workstream` rows with `evidence.kind` still resolve their Workstream Mode. The Desktop UI still reads mixed-era wire fields from an older gateway.
  - Pre-rename pull-request `trail.db` decision rows are read the same way. A merged pre-rename merge row settles its numbered Change (positive integer change or pull-request number only, never a branch) in `GET /cards` `merged_prs` / `governing_trail`, `status` and the Desktop UI.
  - Pre-rename gate ticks fold like `change_gate` under `signal=key`. Pre-rename close rows and `evidence.pr_numbers` lists close escalations in `trail --audit`, and the Desktop Decision History titles them like their canonical names.
  - The five pre-rename pull-request decision names stay reserved, so a user or agent can neither log nor supersede them.
- **Harness schema:** a live `.factonio/harness.json` manifest, the Harness of the Repository's own checks, is schema v3 or v4 only.
  - A live schema v2 manifest fails closed with `schema_version 2 is retired` and the `hermes factonio harness migrate <repo>` command. This happens in `harness check`, `audit`, `show` and Mechanical Verification, the zero-LLM checks before AI review, before any setup, Doctor or hook runs.
  - A live v1 manifest fails with its deprecation error.
  - `harness migrate` still reads a valid v2 (or v3) manifest as its input and upgrades it to v4.
  - Gate-loosening comparison still reads a committed v1, v2 or v3 base Harness. So migrating a committed v2 or v3 Harness to v4 with no other edit reports no gate loosening.
- **External Hermes Kanban boundary:** Hermes Agent's own Kanban still spells a Card's Workstream `tenant` (`kanban.db` `tasks.tenant`, `kanban_create(..., tenant=...)`, `kanban_list(tenant=...)`, `HERMES_TENANT`). `store_kanban.py` is the only Factonio module that translates it, so every other Factonio surface says `workstream`.

See the [CLI reference](cli-and-tools.md) for every live subcommand, agent tool and HTTP route.
