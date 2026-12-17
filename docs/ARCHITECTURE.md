# Factonio architecture

Factonio is a Hermes Agent plugin that runs a phase-based software factory (Define, optional Design, Build,
Verify, [Merge Gate](https://factonio.omnim.ai/docs/reference/glossary/#term-merge-gate)) over Kanban
[Cards](https://factonio.omnim.ai/docs/reference/glossary/#term-card). This page is the stable C4 Level 1 and Level 2 view plus the placement
rules the build enforces. Component-level detail (C4 Level 3) is generated on demand, never committed.

- Security boundaries and controls: [THREAT_MODEL.md](THREAT_MODEL.md)
- Python layering source of truth: [tests/test_architecture_invariants.py](../tests/test_architecture_invariants.py)
- Desktop layering source of truth: [.dependency-cruiser.cjs](../.dependency-cruiser.cjs) and
  [tools/desktop/desktop-sdk-imports.ts](../tools/desktop/desktop-sdk-imports.ts)
- Freshness gate: [.github/workflows/architecture.yml](../.github/workflows/architecture.yml) fails a pull request that
  changes a container, store or seam file below without touching this page (or the `no-arch-change` label).

## System context (C4 level 1)

```mermaid
flowchart LR
  owner([Owner]) -->|CLI, Desktop UI, chat| factonio[Factonio plugin]
  factonio -->|plugin API, hooks, kanban_* tools| hermes[Hermes Agent and Kanban]
  hermes -->|dispatches Cards to| factonio
  factonio -->|git / gh / glab argv via git_cli.py| forge[(Code Forges)]
  factonio -->|Worktrees, .factonio/ Harness| repo[(Target Repositories)]
  hermes -->|model calls| llm[LLM Providers]
  factonio -.->|design_provider: claude-design only| claude[claude CLI]
  factonio -.->|otlp_export: http / both only| otlp[OTLP Collector]
```

| External system | Role | Constraint |
| --- | --- | --- |
| Hermes Agent and Kanban | Hosts the plugin, owns profiles, sessions, the Kanban dispatcher and `kanban.db` | Factonio uses public Hermes APIs only; board reads are read-only (see storage below) |
| Code Forges (GitHub `gh`, GitLab `glab`, local `git`) | Changes, CI status, review threads, merges | Every call is an argv list through [git_cli.py](../src/factonio/foundation/git_cli.py); forge specifics live behind [ports.py](../src/factonio/foundation/ports.py) |
| Target Repositories and `.factonio/` Harness | Code under delivery; Harness hooks, probes and formal models | Harness commands run as the OS user in a throwaway copy at the exact `head_sha` |
| LLM Providers | Phase models for workers, Verification Panels and summaries | Reached only through Hermes model routing; CI never holds model credentials |
| Env Runner toolchains (optional: `mise`, `devcontainer` CLI with `docker` / `podman`) | Opt-in execution environments for deterministic Harness commands | Spawned only as explicit argv through `git_cli.run_process_captured` by [adapters/runners/](../src/factonio/adapters/runners/__init__.py); a `devcontainer.json` declaring the host-side `initializeCommand` is refused before anything spawns, and session containers are removed in `finally` |
| `claude` CLI (optional) | Interactive Claude Design for the Design Phase | Probed on `PATH` only when `design_provider: claude-design`; vendor credential stores are never read |
| OTLP collector (optional) | Receives Factonio's own pipeline traces (OTLP/HTTP `http/json`) | Contacted only when the owner sets `otlp_export: http` or `both` with a validated `otlp_endpoint`; best-effort POSTs from [runtime/otlp_sinks.py](../src/factonio/runtime/otlp_sinks.py) (2 s timeout, no redirects, auth headers only from `OTEL_EXPORTER_OTLP_*HEADERS` env) |

## Containers, processes & ownership (C4 level 2)

```mermaid
flowchart TB
  subgraph gateway["Gateway host (long-lived Hermes process)"]
    runtime["Plugin Runtime: src/factonio/__init__.py register(), hooks, agent tools"]
    api["Dashboard FastAPI router: dashboard/plugin_api.py"]
  end
  subgraph browser["Browser (Hermes Desktop)"]
    ui["Desktop UI: src/desktop/ bundled to desktop/plugin.js"]
  end
  subgraph fresh["Fresh subprocesses"]
    cli["Owner CLI: hermes factonio (commands.py)"]
    worker["Headless factonio Worker Profile (Information Barrier)"]
  end
  ui -->|/api/plugins/factonio/*| api
  runtime --> stores[(Plugin data stores)]
  api --> stores
  cli --> stores
  worker -->|factonio_* tools| stores
  runtime -->|read-only| kanban[(kanban.db)]
  api -->|read-only| kanban
  worker --> wt[(Repo checkouts and Worktrees)]
```

| Container | Process boundary | Responsibility |
| --- | --- | --- |
| Plugin Runtime ([src/factonio/__init__.py](../src/factonio/__init__.py) behind the thin root [__init__.py](../__init__.py) shim, [agent_tools.py](../src/factonio/entrypoints/agent_tools.py)) | Long-lived Gateway host | Registers hooks, agent tools, the CLI and the bundled `factonio:*` skills (`SKILL_NAMES`; the interactive `factonio:onboard` Harness setup runs only in owner chat sessions, never on the worker profile); dispatch-tick watchdog and summary drain; the Workstream pause gate (`orchestrator/pause.py`, installed into `store_kanban.create_workstream_task`, the single Card creation point; no hook reads pause state), its forge gates (`repos/pause_gate.py`, called first by publish, land and restack, which refuse while paused or when pause state is unknown) and the paused-worker push guard in `pre_tool_call`; `pre_tool_call` approval gate for publish and merge, Define handoff gate and Verify handoff gate (a Code Check / Behavior Check Verdict must be a complete report: `agent_tools_verify_handoff.py`, rules in `verification/findings_ledger.py`) on `kanban_complete` and Define role-drift guard on every Define Card tool call but `kanban_block`, which also refuses a copy of a registered Repository without `.git` (`orchestrator/define_guardrails.py`), and the `kanban_block` needs-input handoff check (`agent_tools_intervention.py`); the Retry limit (`orchestrator/retry_limit.py` over the pure `verification/retry_assessment.py`): a refused Build spawns one read-only `assess` Card, whose `kanban_complete` is gated on a valid outcome, and the owner's reserved `retry_limit_decision` is written only by `hermes factonio retry-decision` or the always-approval-gated `factonio_record_retry_decision` (`agent_tools_retry.py`); on a non-POSIX host it skips the heavy imports and registers only an explanatory CLI that exits 1 |
| Dashboard FastAPI router ([dashboard/plugin_api.py](../dashboard/plugin_api.py)) | Long-lived Gateway host | Read-mostly JSON API at `/api/plugins/factonio/`; scrubs `holdout` text and Hermes home paths from every response; `GET /cards?workstream=` kicks the bounded background Merge Gate refresher and `POST /changes/{slug}/{change_id}/refresh-gate` runs one deduplicated manual refresh; `POST /workstreams/{ws}/done` records the owner's confirmed manual Done and `POST /workstreams/{ws}/pause` / `/resume` run the owner's pause and resume (`dashboard/control_actions.py`, `409` with `blocked_by` when refused); additive `/v2/*` read-model routes are thin shells over [projections/](../src/factonio/projections/__init__.py) (see below) |
| Desktop UI ([src/desktop/index.tsx](../src/desktop/index.tsx) -> `desktop/plugin.js`) | Browser renderer | Thin Presentation Adapter over the `GET /status` + `/v2` projections of `dashboard/plugin_api.py`: zero-build bundle on public `@hermes/plugin-sdk` surfaces; one long-poll change feed, server-served `ActionV2` mutations; never renders HTML, never mirrors domain logic |
| Owner CLI ([commands.py](../src/factonio/entrypoints/commands.py)) | Fresh subprocess per `hermes factonio ...` | Owner actions such as `init`, `add`, `start`, `status`, `trail`, `harness`, `publish-change`, `land-change`, `countersign`, `retry-decision` (the owner's Retry-limit decision) and `done` (manual Workstream Done, both refused inside a worker) |
| Worker Profile (`factonio`) | Fresh headless subprocess per Kanban Card | Runs one Phase skill in a Worktree; the Information Barrier hides `holdout/` from Design, Build, Code Check, Formal Check and the Retry assessment, and source and diffs from Behavior Check; its best-effort observer (public `pre_llm_call` / `post_compaction` / `post_api_request` hooks) records the run's own primary-loop model-call timings to `observations.db` |

### Storage write ownership

| Store | Location | Writer | Readers |
| --- | --- | --- | --- |
| `kanban.db` | Hermes home | Hermes Agent (Factonio only through public Kanban APIs) | Factonio, read-only `mode=ro` via [store_kanban.py](../src/factonio/foundation/store_kanban.py) |
| `trail.db` (Decision Trail) | `<HERMES_HOME>/plugin-data/factonio/` | [trail/store.py](../src/factonio/trail/store.py), append-only | CLI, Dashboard, Orchestrator |
| `summaries.db` | `<HERMES_HOME>/plugin-data/factonio/` | [summaries/store.py](../src/factonio/summaries/store.py) (queue + cache) | Dashboard, Desktop UI via API |
| `observations.db` (worker model-call measurements) | `<root HERMES_HOME>/plugin-data/factonio/` (file `0600`, never through a symlink) | [metrics/worker_observation.py](../src/factonio/metrics/worker_observation.py): the observer hooks of a `factonio` Kanban worker apply turn / compaction markers in memory and hand whitelisted timing / output-token scalars to one bounded, non-blocking writer thread, which proves board generation / Card / run / admitted primary-loop attribution read-only and stores them through [metrics/observation_store.py](../src/factonio/metrics/observation_store.py) (rules in [metrics/observation.py](../src/factonio/metrics/observation.py)); per-call rows expire after 30 days, compact per-run summaries stay | `card_repos.observation_run_keys` scopes board-proven runs by explicit registered Repository evidence before `observation_store.read_run_summaries` / `read_run_calls`, read-only. Complete means no detected gap, not a census: a hard exit or shutdown timeout can lose in-flight evidence. |
| `repos.json` and `config.yaml` | Plugin data / root Hermes home | [config/config/](../src/factonio/config/config/) atomic writes | Every layer through `config` |
| `runs/` | `<HERMES_HOME>/plugin-data/factonio/runs/<workstream>/` | Orchestrator and Define/Design workers (`spec.md`, `holdout/`, `design/`) | Workers within their Information Barrier |
| `pr-gates/` | `<HERMES_HOME>/plugin-data/factonio/pr-gates/` | [trail/gate_snapshots.py](../src/factonio/trail/gate_snapshots.py) atomic per-Change files, captured by every remote Merge Gate inspection and [`repos/gate_refresh.py`](../src/factonio/repos/gate_refresh.py) | `GET /cards` (`change_gates`), read-only; `GET /v2/events` `os.stat` fingerprints only |
| `traces/factory-traces.jsonl` (live OTLP file sink, opt-in) | `<root HERMES_HOME>/plugin-data/factonio/traces/` (`0700`, file `0600`) or the owner's `otlp_file_path` | [runtime/otlp_sinks.py](../src/factonio/runtime/otlp_sinks.py): one `flock`ed `O_APPEND` JSON line per written decision / Card run event, only when `otlp_export` is `file` or `both`; never written through a symlink | The owner's OTLP tooling |
| Repository checkouts and Worktrees | `<repos_root>/<owner>/<name>` and its Worktrees | [`repos/`](../src/factonio/repos/__init__.py) operations and Build workers | Mechanical Verification copies at `head_sha` |
| `work/` (throwaway checkouts) | `<root HERMES_HOME>/plugin-data/factonio/work/` (`0700`; system temp fallback unless it and `plugin-data/factonio/` are both owned, writable, real directories, `work/` with no group/other bits and `plugin-data/factonio/` with no group/other write bits) | [harness/work_root.py](../src/factonio/harness/work_root.py): one owner-`flock`ed `prove-*` run dir per `prove-red` run (and `mv-*` when no slot is usable), removed when it ends; dead owners' dirs swept on the next run; Mechanical Verification reuses a `flock`-held `mv-slots/<sha256(approval_key)[:16]>/slot-<n>/` (lowest free of 8), emptied before use and before its lock is released, never swept; [harness/storage.py](../src/factonio/harness/storage.py) `harness check` diagnostics only `lstat` it and clone one `.factonio-cow-probe-*` file into it, removed at once | That run's setup, hooks and read-only probes only; `harness check` `storage` |
| `host-locks/` | `<root HERMES_HOME>/plugin-data/factonio/host-locks/` (`0700`, files `0600`, never through a symlink) | [harness/runtime_parts/host_lock.py](../src/factonio/harness/runtime_parts/host_lock.py): `hooks.lock` (`flock` exclusive for an `exclusive` hook, else shared) behind the `hooks.turnstile`, held around scheduled hooks; never swept | Scheduled runs on the host. The owner can exclude non-exclusive Repositories via [host policy](configuration.md#exclusive-hooks). |
| `caches/<id>/` (persistent Repository caches) | `<root HERMES_HOME>/plugin-data/factonio/caches/<sha256(approval_key)[:16]>/` (`{cache_dir}`; `harness check` `storage` compares its filesystem with the checkout's and `work/`'s and may clone one probe file from it) | [harness/runtime.py](../src/factonio/harness/runtime.py): `cache_root_scope` holds a shared `flock` on `.inuse.lock` while setup, hooks and read-only probes use the `cache_env` tool caches and `slot-<n>.lock` slots; [`repos/cache_gc.py`](../src/factonio/repos/cache_gc.py): read-only `cache status` and owner-only `cache prune` (exclusive non-blocking locks, busy entries kept, rename to `caches/.trash-*` / `work/.trash-*`, symlink-safe removal; refuses a symlinked or foreign `caches/` / `work/`) | Runs of the same approval key; `cache status` |
| `caches/<id>/deps/` (dependency snapshots) | `{cache_dir}/deps/` (`0700`) | [harness/dep_snapshot.py](../src/factonio/harness/dep_snapshot.py): lockfile-keyed copy-on-write snapshots sealed by setup (`<key>/` `0500` with `meta.json` + `tree/`, `<key>.lock`/`.store.lock` `flock`s, `<key>.used` LRU stamp); keys, entry and eviction policy are pure in [harness/dep_policy.py](../src/factonio/harness/dep_policy.py); `cache prune --deps` evicts unlocked entries | Setup of the same approved Repository only, through clones; `cache status` |

## Enforced layering & placement rules

### Python layers

A module imports only from its own layer or a layer below. Cycles (including lazy imports) fail the build.
`MODULE_LAYERS` in [tests/test_architecture_invariants.py](../tests/test_architecture_invariants.py) assigns every
production component, and an unmapped component fails closed.

| Layer | Holds | Placement rule |
| --- | --- | --- |
| Foundation | Vocabularies, validators, subprocess and Kanban seams, ports and registries | Stdlib-first, no upward imports, zero policy duplication |
| Config & Storage | Settings, `trail.db` and `summaries.db` stores | Owns persistence; fails closed on corrupt or unreadable stores |
| Pure Core | Verification, Formal Check, Harness, Arena, metrics | Decisions and state transitions; I/O imports only under the shrink-only `PURE_CORE_RATCHET` |
| Domain Operations | Repositories, Orchestrator, issues, watchdog, summary hooks, `/v2` read-model projections | Compose core decisions with forge and storage effects (`projections/` composes them read-only) |
| Adapters | CLI, agent tools, Dashboard router, forge adapters, Env Runners, Report Parsers, Formal Backends, Stack Packs, root `__init__` | Gather inputs, call the core, render; no shadow policy |

Forge adapters ([adapters/](../src/factonio/adapters/__init__.py)) are registered explicitly in code.
They are reached only through `registries.FORGE_REGISTRY` and the `ports.ForgeAdapter` protocol, never imported by
core modules. The built-in Env Runners ([adapters/runners/](../src/factonio/adapters/runners/__init__.py): `host`,
`mise`, `devcontainer`) are registered the same way into `registries.ENV_RUNNER_REGISTRY`, behind the
`ports.EnvRunner` / `ports.EnvSession` protocols. A [Harness](https://factonio.omnim.ai/docs/reference/glossary/#term-harness)
`runtime` object becomes an immutable `ports.EnvRunnerConfig` only through `registries.validate_runtime_config`.
Every runner spawns its commands through `git_cli.run_process_captured`, never `subprocess` directly. The runner is
opt-in per Repository (`host` by default) and only ever runs deterministic Harness commands. Git probes,
gate-loosening, owner approval, hidden scenario isolation and LLM worker sessions stay on the host. A
`devcontainer.json` declaring `initializeCommand` is refused before anything spawns.
`src/factonio/orchestrator/contracts.py` (`contract_runtime_lines`) renders the matching wrapper instructions into
Build and [Behavior Check](https://factonio.omnim.ai/docs/reference/glossary/#term-behavior-check) Cards for
non-`host` runners only.

Report Parsers ([adapters/reports/](../src/factonio/adapters/reports/__init__.py)) and Formal Backends
([adapters/formal/](../src/factonio/adapters/formal/__init__.py)) are registered the same way into
`registries.REPORT_PARSER_REGISTRY` and `registries.FORMAL_BACKEND_REGISTRY`, behind the `ports.ReportParser` and
`ports.FormalBackend` protocols. The built-in parsers are `sarif`, `mutation_v2`, `code_health`, `junit`, `lcov`,
`coverage_py`, `flag_audit`, `otel_traces`, `cobertura`, `jacoco` and `journey_perf`. `journey_perf` reads raw
per-sample journey latency evidence and gates it against the hook's owner-declared `report.journeys` contracts. Those
are immutable `journey_contract.JourneyContract` values in a dependency-free Foundation leaf that `ports.ReportConfig`
holds. A parser is pure and zero-I/O: bytes in, an immutable `ports.ReportSummary` out, and `ports.ReportParseError`
on any malformed, oversized or non-finite input. For the coverage parsers, the summary's read-only `line_coverage`
maps each file to its `ports.FileLineCoverage` covered / missed line sets. For `otel_traces`, its read-only
`attribute_presence` counts the spans carrying each attribute key. Its `event_presence` maps each span event name to
its `ports.EventPresence` (occurrences, own-attribute counts). A hook `report` object becomes an immutable
`ports.ReportConfig`, with every published threshold default filled in, only through
`registries.validate_report_config`. A backend stages its files in a throwaway temp dir and spawns argv lists only
through `git_cli.run_process_captured`. A formal trace config becomes a `ports.FormalBackendConfig` only through
`registries.validate_formal_config`, which defaults its `backend` key to `quint`. `adapters/formal` is the only
adapter package allowed one non-Foundation import, `verification.formal`, on an explicit allowlist in the
architecture test.

Report parsing is opt-in per hook and host-only. The
[Pure Core](https://factonio.omnim.ai/docs/reference/glossary/#term-pure-core) `src/factonio/harness/reports.py`
evaluates thresholds (`evaluate_report`), canonical gate loosening (`report_loosening`) and changed-line coverage
(`report_rel_path`, `hunk_added_lines`, `apply_changed_line_coverage`). Its thin shell reads the report confined to
the Repository root without following symlinks, at most the parser's 16 MiB cap, and never inside a runner session.
Only for a bounded `min_changed_line_coverage` does it diff the checkout against the PR base, with read-only `git`
(`changed_lines`). Owner approval digests every hook `report`. A `junit` report's owner-approved
`ports.QuarantinedTest` entries (`quarantined_tests`) are judged on one host UTC day per run (`run_harness_hooks`).
The Pure Core picks the active ids (`active_quarantined_tests`), which reach the hook as
`FACTONIO_QUARANTINED_TESTS`. It fails expired or over-90-day entries and flags new or extended quarantines as
loosening. The exit code stays authoritative. The `quint` backend is the default. `tlc` is opt-in and runs `java`
with `$FACTONIO_TLA2TOOLS_JAR`, rejecting a replay whose distinct-states count is below its record count.

The declarative [Stack Packs](https://factonio.omnim.ai/docs/reference/glossary/#term-stack-pack)
([adapters/stacks/](../src/factonio/adapters/stacks/__init__.py)) are the checked-in `*.yaml` files named in its
`BUILTIN_STACK_PACK_FILES` tuple, never a directory glob. They are decoded by a safe YAML loader or its strict stdlib
fallback, validated by `registries.validate_stack_pack` and registered once into `registries.STACK_PACK_REGISTRY` as
immutable `ports.StackPack` records. Each pack's `toolkit` is a tuple of `ports.StackToolkitEntry`: a capability
`tool` matching `validators.TOOLKIT_TOOL_RE`, a non-reserved hook `kind` and an optional starter `hook`.
`validate_stack_pack` checks the toolkit for repeated hooks and (tool, kind) pairs.
[harness/profiles.py](../src/factonio/harness/profiles.py) derives stack profiles, fallback hooks, mutation
templates, `cache_env`, `slotted_cache_env`, `regenerable_dirs` and the schema-v4 manifest `toolkit` from that
registry with zero I/O. It reaches Foundation through `registries` alone, so it stays at one efferent component under
the Stable Dependencies check. Each pack declares which of its own `cache_env` names are `slotted_cache_env`, and
`validate_stack_pack` enforces the subset. `harness/runtime.py` gives setup and every hook the lowest free `flock`ed
`slot-<n>` (of `CACHE_SLOTS`) for exactly the effective slotted names: the matched packs' union minus manifest
`null` opt-outs. When every slot is busy or unlockable, it falls back to an unlocked throwaway scratch directory, so
no pack-specific key is hard-coded there.

### `/v2` read-model seam

[projections/](../src/factonio/projections/__init__.py) (Domain Operations) is the server side of the thin-client
contract: every label, state, eligibility and change notification a `/v2` client renders is computed there once.

- `taxonomy.py` and `actions.py` are pure. They hold the canonical decision registry (legacy codes are aliases of one
  canonical entry, plus the recordable `phases[]`) and the `ActionV2` builders. A builder's endpoint, pins and inputs
  post unchanged to an existing mutation route, and `accepts_idempotency_key` marks the endpoints that replay an
  `idempotency_key`.
- `watermark.py` reads `kanban.db` / `trail.db` `mode=ro` plus `os.stat` fingerprints of `pr-gates/`, `repos.json`,
  `harness_approvals.json` and the root `config.yaml`. It binds each database's lineage (file identity plus the row at
  the cursor's maximum), so a same-path recreation resets. Its opaque base64url cursor is the stateless, restart-safe
  key of `events.py` (`GET /v2/events`, ETag / `304` / long-poll) and of the bounded in-process `memo.py`.
- `store.py` (thin shell) and `store_codec.py` (pure) persist memoized Workstream views, the open audit rows and the
  `GET /status` shares as strict-JSON files outside the Hermes home (`docs/configuration.md`, Local storage). The first
  read of a home in a process seeds `memo.py` with each entry valid for this exact source, Python, store files and home.
  Each enters under its stored version, so the normal read hits or misses as if the writer had stayed alive and the
  store adds no freshness rule. Nothing is loaded at import, and `memo.clear()` never reloads.
- `ledger.py` serves `GET /v2/trail`: a pure opaque `(ts, id)` keyset cursor, presets, taxonomy-driven search and
  facets over one `trail.db` read snapshot (count, facets and page agree). `POST /v2/trail/decisions` records the
  kind in `evidence.decision_kind`. `trail/audit.py` treats a matching `note` / `correction` row as non-enacting.
- `insights.py` (`GET /v2/insights`) dates loaded cards into facts with the `metrics.kpi` rules, buckets them per UTC
  day (hourly for `24h`) and folds every KPI tile from that one bucket list. Its loader reads the stores once per
  watermark (memoized). Opt-in `performance=1` adds `performance.py` (pure) series over the same buckets: finished
  worker runs from `task_runs` with their scoped `observations.db` summaries (read per request) and successful
  Mechanical Verification receipts from `trail.db`. The quality inputs share their one transaction per store, retried
  boundedly while the watermark moves. No other read model opens `observations.db`.
- `workstreams.py` (`GET /v2/workstreams`, `GET /v2/workstreams/{workstream}`) folds the `metrics.workstream_summary`
  unit facts into the 5-state status, titles, vendors, integer timers and unit `actions[]`. `done` comes only from
  `metrics.workstream_closure`. An all-merged Workstream it does not close is `waiting` with `status_reason`
  `between_units` ("Between units"). The list summary is a
  slice of the memoized detail (keyed by each
  [Workstream](https://factonio.omnim.ai/docs/reference/glossary/#term-workstream)'s watermark version), so list and
  detail always agree.
- `workstream_pause.py` serves `paused` on both reads, `null` when the pause state cannot be established. It is read
  per request, outside every memo. The list reads only its page's rows, in one batch (`orchestrator.listed_paused`).
  After owner status's store checks, one chunked Trail query and one hold Card query feed
  `verification.pause.settled_state`. The Card creation gate and the owner's pause and resume read the same rule. The
  detail reads the same batch for its row. Only when paused does it read owner status's `pause_fields`, for its
  host-path-redacted `pause` summary. A Trail that cannot be read leaves both reads `200` with `paused: null`. A paused
  Workstream shows `Paused` in the status label slot.
- `inbox.py` (`GET /v2/inbox`, `GET /status` `attention`) turns those same memoized Workstream views, the `repos.py`
  harness snapshot and the `trail --audit` flagged rows into attention items. A Workstream's `needs_you_count` is its
  needs-you item count and `/status.attention` is the global inbox `summary`.
- `interventions.py` (pure) gives every inbox item its `intervention`. It binds an `intervention_request` or
  `role_drift` Trail row to a needs-input Card's newest block event only when both carry the same run id, so a request
  from an earlier run never resurfaces. Each `intervention` carries a `request_key` (an opaque digest, the same for every
  read of one request), and its draft-only `responses[]` mark the one draft naming the Card `generic`.
  `intervention_reads.py` loads those facts with three card-id-indexed queries
  per read, whatever the number of Cards, and replaces every reported checkout path with its registered slug.
  The producer side is `entrypoints/agent_tools_intervention.py`: the worker tool `factonio_request_intervention`
  appends a validated, run-bound `intervention_request` row, and the `pre_tool_call` handoff check refuses a
  `needs_input` `kanban_block` without one (at most twice per process). Both decide in `interventions.py`.
  Only `GET /v2/inbox/{item_id}` calls `intervention_reads.load_detail`. It reads one Card's events, comments, runs
  and Trail rows with a fixed number of card-id-indexed queries, inside one snapshot per store. The read is redone
  unless the watermark is unchanged since the inbox item was read. `interventions.detail` serves the whole worker
  message through `served.served_lines`, the line policy the investigation report viewer also uses.
  Only `POST /v2/inbox/{item_id}/recheck` re-checks a guard-reported blocker (`dashboard/control_actions.py`). Each
  reported checkout must literally be the registered root the item names or a worktree its git lists, with no
  symlink in any component (`intervention_reads.repo_of`). Before any git process starts,
  `git_storage.prove_storage` proves the root's `.git` self-contained by allowlist: every entry a real directory or
  regular file, no outward pointer, within an entry budget. `git_cli.inert_status_paths` then reads it pinned to that
  storage with checkout-configured code, locks and lazy fetches off. A gitlink in the index or `HEAD` makes it `unavailable`. One `blocker_recheck` Trail row records the verdict (`interventions.recheck_verdict`), and the throttle
  check shares its write transaction. The list brief projects the newest row into `condition.check`.
- `specialists.py` serves a Unit's `specialist_review`, the `specialist_rejection` inbox item and the Repository
  policy view. It never decides a review. Its shell calls `repos/specialist_gate.specialist_reviews`, the reader the
  publication and landing gates use, over the Workstream read's lent `trail.db` / `kanban.db` snapshots. It reads
  only for a Unit whose Repository stores a policy or whose exact target any Workstream recorded a roster for (one
  roster index per `trail.db` revision). Its pure core adds served labels,
  tones and the pinned `countersign_specialists` / `revoke_countersign` actions. `GET /status` advertises
  `specialist_reviewers`.
- `/v2` routes in `dashboard/plugin_api.py` parse the raw query (errors are `{"detail": {"code", "message"}}`, never
  FastAPI's list-shaped 422), validate through `dashboard/schemas.py` (the source of `api.generated.ts`) and scrub.
- `repos.py` serves `GET /v2/repos*` and `GET /v2/policy`. It computes pure Repository > global > default inheritance
  with an explicit `source` per setting, and approval policies fail closed to `ask`. It derives harness trust from
  direct `.factonio/` and approval store reads, and builds a Doctor summary that spawns nothing. A corrupt
  `config.yaml` / `repos.json` is a `503`. Its `telemetry` block is `metrics.otlp.telemetry_view` plus an env
  auth-header count (never a path, invalid endpoint or header name / value). It creates no `traces/` file and opens no
  socket.
- `POST /v2/refresh` (capability `v2_refresh`) is the one `/v2` kick. It runs the summary drainer and, for a
  `workstream`, the TTL-throttled Merge Gate refresher over the memoized view's `gate_targets` (v1
  `GET /cards?workstream=` semantics). It returns `202` without waiting on the forge.
- `/v2` GETs never write, spawn or start a background refresh / drain: `TestV2ReadModelsHaveNoSideEffects` in
  [tests/test_architecture_invariants.py](../tests/test_architecture_invariants.py) enforces it on the AST.

### Desktop layers

```text
index.tsx -> views/ -> components/ -> api/ -> pure/ | styles/ | types/
```

- `src/desktop/` is a Thin Presentation Adapter over [dashboard/plugin_api.py](../dashboard/plugin_api.py) projections.
  It reads only `GET /status` and the `/v2/*` routes (plus, at most, the `GET /workstreams/{ws}/report` document). No
  v1 read route (`/cards`, `/trail`, `/metrics`, `/models`, `/repos`, `/doctor`, the `/workstreams` list) is requested,
  as [src/desktop/test/v2-cutover.test.ts](../src/desktop/test/v2-cutover.test.ts) enforces.
- `api/v2.ts` is the typed `/v2` client (shapes from the generated `types/api.generated.ts`), with capability gating
  from `GET /status.capabilities`. `api/live.ts` runs one long-poll change feed per plugin instance
  (`GET /v2/events?since=…&wait=20`). The feed invalidates only the query families its events name and backs off on
  errors. `api/actions.ts` executes a server-served `ActionV2` (`endpoint`, `pins`, `inputs`, confirmation, idempotency key).
  The only other writes are explicit owner controls: `POST /v2/trail/decisions`, `PATCH /repos/{slug}`,
  `POST /repos/{slug}/harness/audit`, `POST /workstreams/{ws}/archive`, `POST /workstreams/{ws}/done` (Mark Done,
  offered only while the served status is not `done` and `GET /status` advertises `workstream_done`, eligibility
  decided by the server) and `POST /v2/refresh`. `api/locks.ts` keeps one context-wide single-flight lock and the last
  server refusal per target and mutation kind, so a row remounted by the refetch a `409` triggers keeps both.
- The rail's open/closed choices are one status-keyed `ctx.storage` override store (`rail.disclosure`,
  `api/host.ts` `useDisclosure`): an override applies only while the served status it was made at holds.
  `views/rail/railData.ts` `reconcileDisclosure` observes every workstream, unit and spine stage of each served list
  (collapsed or filtered out too) and deletes mismatched overrides. Defaults follow the served `status` / `activity`.
- `views/` holds one directory per surface (`page/` shell, `inbox/`, `workstreams/`, `ledger/`, `insights/`,
  `repos/`, `rail/`, `ambient/` Beacon, `directives/` `::your-turn`, `settings/`). Each renders loading, error, empty
  and content states from server-projected status, labels, tones and actions.
- `views/inbox/InterventionCard.tsx` is the one card of an inbox item in the Work tab, the Inspector and the sidebar
  stack. It renders the served `intervention` and `actions[]` and reads `GET /v2/inbox/{item_id}` only while the card
  is shown, keeping that detail only while its `request_key` matches the listed item's. A draft button places the
  served `draft` in the chat composer (else the clipboard) and sends nothing.
- `pure/` holds Pure Presentation Helpers only (durations, relative time, plurals, sparkline geometry, route query
  params), never mirrored domain logic. [.factonio/frontend_mirror_baseline.json](../.factonio/frontend_mirror_baseline.json)
  pins zero mirror violations and its exact production LOC, so it can only shrink.
- Strictly downward and acyclic, enforced by [.dependency-cruiser.cjs](../.dependency-cruiser.cjs) (`bun run desktop:arch`).
- `pure/` is I/O-, React-, DOM- and SDK-free. Host externals (`react`, `@hermes/plugin-sdk`) enter as runtime values
  only through `api/`, which [tools/desktop/desktop-sdk-imports.ts](../tools/desktop/desktop-sdk-imports.ts) enforces
  on the AST.
- `desktop/plugin.js` is generated: edit `src/desktop/` and run `bun run build:desktop`.

### Single-source seams

| Seam | Owns | Never |
| --- | --- | --- |
| [platform_support.py](../src/factonio/foundation/platform_support.py) | Supported-OS policy and the unsupported-platform message (`posix_support_error`) | Restate the supported-OS policy or message elsewhere |
| [vocabulary.py](../src/factonio/foundation/vocabulary.py) | Canonical Phase, policy, Verdict and Workstream vocabularies and barrier text helpers | Redefine a vocabulary elsewhere |
| [validators.py](../src/factonio/foundation/validators.py) | Boundary validation and identifier normalization (`FULL_SHA_RE`, `cache_env`, `regenerable_dirs`, runner paths, `mise` tool specs and `TOOLKIT_TOOL_RE` toolkit tool ids) | Coerce invalid input in an adapter |
| [git_cli.py](../src/factonio/foundation/git_cli.py) | Every `git` / `gh` / `glab` subprocess call, the captured target-command runner (`run_process_captured`: process-group timeouts, raw-byte output digests) and Git location env scrubbing (`clean_git_env`) | Shell strings or ad hoc `subprocess` calls |
| [store_kanban.py](../src/factonio/foundation/store_kanban.py) | Locating and opening `kanban.db` read-only; `tenant` -> `workstream` translation | Raw Kanban DML from Factonio |
| [ports.py](../src/factonio/foundation/ports.py) + [registries.py](../src/factonio/foundation/registries.py) | Forge Adapter, Env Runner, Report Parser and Formal Backend protocols, `StackPack` (with its `StackToolkitEntry` toolkit) / `EnvRunnerConfig` / `ReportConfig` (with its `RequiredEvent` and `QuarantinedTest` entries) / `ReportSummary` (with its `EventPresence` tallies) / `FileLineCoverage` / `FormalBackendConfig` records, normalized shapes and explicit registries (`FORGE_REGISTRY`, `ENV_RUNNER_REGISTRY`, `REPORT_PARSER_REGISTRY`, `FORMAL_BACKEND_REGISTRY`, `STACK_PACK_REGISTRY`) | Runtime plugin discovery or core imports of concrete adapters |
| [workstream_closure.py](../src/factonio/metrics/workstream_closure.py) | The one Workstream closure rule: done only when the planned unit count (quick: 1) is merged or a standing manual Done (`close_workstream` Trail row) holds, shared by the `/v2` status and the spawn guard (`orchestrator/guards.py`); manual Done over one snapshot (`manual_done_decision`: eligibility, then this rule as is and with the candidate Done row), recorded only by [orchestrator/workstream_done.py](../src/factonio/orchestrator/workstream_done.py) for CLI `done`, `POST /workstreams/{ws}/done` and the owner / orchestrator tool `factonio_mark_done` | Infer `done` from merged Changes elsewhere or write a Done row outside `workstream_done.py` |
| `registries.validate_report_config` / `validate_formal_config` | Turning a hook `report` object or a formal trace config into its immutable, registry-validated config | Validate report or formal configs anywhere else |

## Component map (on-demand C4 level 3)

`tools/generate_arch_map.py` derives the component map from the code itself. It reads `LAYER_ORDER`,
`MODULE_LAYERS` and `PURE_CORE_RATCHET` from the invariants test via AST without importing it, scans production
imports, and fails closed on unmapped components, cycles or upward edges.

```bash
python3 tools/generate_arch_map.py                         # Markdown: backbone spine, wiring, hubs, inventory
python3 tools/generate_arch_map.py --focus orchestrator    # one component: internal DAG, callers, callees
python3 tools/generate_arch_map.py --json                  # deterministic machine-readable report
python3 -S tools/generate_arch_map.py --no-desktop --json  # stdlib-only, skip the Desktop scan
python3 tools/generate_arch_map.py --require-desktop       # fail unless depcruise scans src/desktop/
python3 tools/generate_arch_map.py --out docs/architecture-map.md  # write atomically (gitignored)
python3 tools/generate_arch_map.py --repo <path>           # map another checkout
```

The Level 3 map is generated rather than committed, because it changes with nearly every pull request. A
committed copy would go stale or cause merge churn between parallel
[Units](https://factonio.omnim.ai/docs/reference/glossary/#term-unit). The generator is always exact for the
checkout it runs on. CI runs it on every pull request, so a layering violation fails there first.
