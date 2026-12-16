# Journey contracts: workflow, limits and examples

Scope: how an owner declares a latency bound for one user journey, how each Phase treats it, how a contract changes, what it never proves, and three validated examples.

**[← README](../README.md)** · [Configuration](configuration.md#journey-contracts) · [Pipeline](pipeline.md) · [CLI, tools and API](cli-and-tools.md)

A journey contract is the owner's written latency bound for one thing a user does, such as submitting an order or opening a sidebar. It lives on a required `custom` hook of the schema-v4 `.factonio/harness.json`, whose `report` uses the `journey_perf` parser. [Configuration](configuration.md#journey-contracts) holds the exact schema, evaluation rules and violation codes. The [Manual](https://factonio.omnim.ai/docs/learn/journey-contracts/) explains the concepts.

Factonio has no global latency default. Every number on this page is an example of one owner's choice, never a value to copy.

## Roles

| Who | Does | Never does |
| --- | --- | --- |
| Owner | Picks the journeys, targets, workloads and any ceiling, then approves the Harness digest | Delegates a target to an agent |
| Onboard | Finds existing latency expectations and probes, asks the owner, proposes a contract as a Harness upgrade | Invents a target, sample count, workload or ceiling |
| Define | Names the journeys a Workstream affects and raises missing coverage as an owner question | Plans a raised target, a ceiling or a probe edit |
| Build | Keeps every journey green or blocks `needs_input` with the measured evidence | Edits a contract, its `probe` or its `fixtures` |
| Mechanical Verification | Runs the probe, computes the statistic from raw samples and gates the Change | Trusts a number the probe prints |
| Code Check and Behavior Check | Judge probe fidelity: real end boundary, honest proxy label, realistic workload | Accept a weakened contract without an owner acceptance |

## Workflow

1. **Discover.** Onboard lists the journeys users feel and every existing expectation, such as SLO docs, CI timing gates or benchmark suites. It adopts an existing probe first (pytest-benchmark, k6, hyperfine, Lighthouse CI, criterion, `go test -bench`).
2. **Ask.** The owner answers which journeys matter, where each ends, cold or warm, the statistic and the target. A journey without an answer stays an open gap, never a placeholder contract.
3. **Declare.** The contract and its probe land as a Harness change. Check it with `hermes factonio harness check <repo> --json` and list it with `hermes factonio harness journeys <repo> --json`, which runs nothing.
4. **Approve.** The owner reviews the printed command list and runs `hermes factonio harness approve <repo>`. Workers are refused (`owner-only`).
5. **Inherit.** Define, Build and both Verify Cards list each journey in force with its trigger, boundary signal, statistic, target and ceiling, plus a no-weakening instruction.
6. **Measure.** Mechanical Verification runs the hook at the exact head. The probe writes raw samples, and Factonio judges them on the host UTC day.
7. **Land.** A journey receipt holds only while the head and the resolved base commit still match the ones it measured. A UTC day change alone never forces remeasurement. With a ceiling, the receipt also expires after the earliest active ceiling `review_by` day (that day included). Without one, it has no date expiry. A new head, a moved base or an expired ceiling reruns Mechanical Verification first ([Receipt freshness](configuration.md#receipt-freshness)).

Check any evidence file by hand without running anything:

```bash
hermes factonio harness journeys . --evidence build/factonio/journeys/orders.json --json
```

It exits 0 only when every contracted journey passes. A journey that misses during Build is a `needs_input` block with this output, never a contract edit.

## Changing a contract

Every contract is part of the owner's approval digest, so every edit needs a fresh `hermes factonio harness approve <repo>`.

- **Tightening** (a lower `target`, `le` to `lt`, more samples, a larger workload, a removed or earlier ceiling, a new journey) needs only that approval.
- **Loosening** (a raised target, an added or extended ceiling, an edited identity field, a removed journey, any change to a pinned `probe` or `fixtures` file) blocks the merge. [Journey loosening](configuration.md#journey-loosening) lists every case.

A loosening merges only through an owner acceptance of that exact Change:

```bash
hermes factonio harness approve <repo> --ref <full head sha> --base <ref> --accept-journey-loosening --why "<rationale>" [--allow-path <file>]... --json
```

- Only the owner can run it. In the `factonio` worker profile or a Kanban worker run it exits 1 and writes nothing.
- The Change may touch only `.factonio/` and the journeys' `probe` / `fixtures` files. A product Change never accepts its own yardstick change, so ship the contract change first as its own Change.
- Companion files that must change with the contract, such as tests or docs pinning the old numbers, are allowed only when the owner names each one exactly with a repeatable `--allow-path <file>`. Every other changed file must be named, and every named path must be a changed file: a glob, a directory, an unchanged file or a yardstick path refuses.
- The acceptance binds the Repository, base SHA, head SHA, journey-findings digest and the named `allowed_paths`. A new commit, a moved base or any extra finding voids it.
- Agent tools, Specification text and countersign rows never count. [Owner acceptance](configuration.md#owner-acceptance) has the full rules.

A **ceiling** is the owner's dated exception for a known miss: `value` above `target`, an `owner`, a `reason` and a `review_by` date at most 90 days ahead. A miss within it passes as `within_ceiling` and is still listed under `target_misses`. Nothing renews or relaxes a ceiling automatically, and an overdue one fails the journey.

## Limits

A passing journey proves less than it seems. These limits are deliberate:

- **CI reproducibility only.** Every result carries `claim: "ci_reproducibility"`. It shows the probe met the target on the runner that measured it, never a production SLO. `production_slo` is reference text that nothing verifies.
- **Latency only.** No throughput, memory, bundle size or error budget, and no statistical significance test or noise model. A noisy runner can fail a tight `max`, so pick the statistic and the sample count with that in mind.
- **A proxy is only as honest as its label.** A `proxy` journey with a simulated provider measures your code, not the network or the vendor. Code Check and Behavior Check judge whether the end boundary, proxy label and workload are faithful.
- **Only declared files are pinned.** Loosening detection watches the `probe` and `fixtures` paths. An indirect change elsewhere that alters what the probe measures is left to Code Check.
- **Cold is per process.** A cold sample starts a fresh process with empty in-process caches, unless the probe does more. The OS page cache is not dropped.
- **Acceptance is narrow.** It covers one head, has no revocation command and no Dashboard surface. Edits to CI workflow files that run the hook are left to Code Check and the owner's merge review.
- **No automatic numbers.** Factonio never derives a target from measurements and never proposes a relaxation.

## Example: trading order acknowledgement

A trading desk owner wants order acknowledgements fast under load. The CI probe replays a seeded order mix against a simulated exchange, so the journey is a `proxy` with `provider: simulated`. The venue's real acknowledgement time is only `production_slo` reference text.

```json
{"name": "journeys-orders", "kind": "custom", "command": "python3 tools/journeys/order_ack_probe.py", "optional": false,
 "report": {"parser": "journey_perf", "path": "build/factonio/journeys/orders.json", "journeys": [
  {"id": "trading.order.ack", "trigger": "a trader submits a limit order",
   "end_boundary": {"description": "the order gateway returns the exchange acknowledgement to the client", "signal": "order.ack"},
   "scope": "proxy", "proxy_of": "order acknowledgement from the live venue", "provider": "simulated",
   "phase": "completion", "cache": "warm", "metric": "latency", "statistic": "p99", "unit": "ms",
   "target": 25, "target_comparison": "le",
   "workload": {"description": "replayed order mix of limits, cancels and market orders on a seeded book", "scale": {"orders": 20000, "symbols": 50}},
   "concurrency": 200, "environment": "dedicated CI runner, 8 vCPU, in-process simulated exchange",
   "production_slo": "venue acknowledgement p99 under 10 ms at the colocated gateway",
   "samples": {"min": 1000, "warmup": 200, "max_failures": 1, "timeout_ms": 1000},
   "probe": "tools/journeys/order_ack_probe.py", "fixtures": ["tests/fixtures/orders/**"]}]}}
```

- `p99` needs at least 100 samples to differ from the maximum. Here `samples.min` is 1000.
- `cache: warm` and `concurrency: 200` describe a trading session in progress, not a cold start.
- A rejected or timed-out order reports another `outcome` or `signal` and counts as a failure, so at most one is tolerated.

## Example: streaming chat first token and completion

A chat product owner cares about two moments of one reply: the first token, when the user sees the answer start, and the full reply. They are two journeys with distinct `phase` values and end boundaries, so a fast first token can never hide a slow completion.

The probe streams from a simulated provider with a fixed token schedule, which keeps CI deterministic and free of vendor cost. The real provider appears only as `production_slo` reference text.

```json
{"name": "journeys-chat", "kind": "custom", "command": "node tools/journeys/chat_stream_probe.mjs", "optional": false,
 "report": {"parser": "journey_perf", "path": "build/factonio/journeys/chat.json", "journeys": [
  {"id": "chat.reply.first-token", "trigger": "a user sends a message in an open chat",
   "end_boundary": {"description": "the first reply token is rendered in the transcript", "signal": "chat.first-token"},
   "scope": "proxy", "proxy_of": "streaming reply from the real model provider", "provider": "simulated",
   "phase": "first_useful_result", "cache": "warm", "metric": "latency", "statistic": "p95", "unit": "ms",
   "target": 800, "target_comparison": "le",
   "workload": {"description": "seeded conversation with a long system prompt and a fixed simulated token schedule", "scale": {"prompt-tokens": 2000, "reply-tokens": 500}},
   "concurrency": 4, "environment": "CI Linux runner, simulated provider at 20 ms per token",
   "production_slo": "real provider first token p95 under 1500 ms",
   "samples": {"min": 40, "warmup": 5, "max_failures": 0, "timeout_ms": 30000},
   "probe": "tools/journeys/chat_stream_probe.mjs", "fixtures": ["tests/fixtures/chat/**"]},
  {"id": "chat.reply.complete", "trigger": "a user sends a message in an open chat",
   "end_boundary": {"description": "the last reply token is rendered and the input is enabled again", "signal": "chat.done"},
   "scope": "proxy", "proxy_of": "streaming reply from the real model provider", "provider": "simulated",
   "phase": "completion", "cache": "warm", "metric": "latency", "statistic": "p95", "unit": "ms",
   "target": 12000, "target_comparison": "le",
   "workload": {"description": "seeded conversation with a long system prompt and a fixed simulated token schedule", "scale": {"prompt-tokens": 2000, "reply-tokens": 500}},
   "concurrency": 4, "environment": "CI Linux runner, simulated provider at 20 ms per token",
   "production_slo": "real provider full reply p95 under 20000 ms",
   "samples": {"min": 40, "warmup": 5, "max_failures": 0, "timeout_ms": 30000},
   "probe": "tools/journeys/chat_stream_probe.mjs", "fixtures": ["tests/fixtures/chat/**"]}]}}
```

- A sample whose UI still shows a typing indicator reports another `signal`, so it fails instead of passing early.
- An `end_to_end` journey can never use a simulated provider. Measuring the real provider in CI would be `scope: end_to_end` with `provider: real`, and that gate inherits the vendor's noise and outages.

## Example: Factonio cold sidebar

The [sidebar benchmark](examples/journey-contracts/README.md) runs in Factonio’s manual full CI suite. It reports timings without blocking on latency. The following [example contract](examples/journey-contracts/factonio-cold-sidebar.json) shows how a Repository could instead enforce the original strict target:

```json
{"name": "journeys-cold-sidebar", "kind": "custom", "optional": false,
 "command": "python3 tools/journeys/cold_sidebar_probe.py --scale proposal --out build/factonio/journeys/cold-sidebar.json",
 "description": "Example Factonio cold sidebar journeys: a synthetic proxy of the dashboard API reads the Desktop sidebar cold open mounts with (177 x 6 cards, 2,000 trail rows), neither a real-history nor an Electron render guarantee, every sample strictly under 2 s max per decisions d_27e321e9ff39 and d_0947798e1a78.",
 "report": {"parser": "journey_perf", "path": "build/factonio/journeys/cold-sidebar.json", "journeys": [
  {"id": "factonio.sidebar.cold.first-useful", "phase": "first_useful_result", "concurrency": 1,
   "trigger": "the owner opens the Factonio Desktop sidebar on a freshly started dashboard API",
   "end_boundary": {"description": "GET /status and the first GET /v2/workstreams page both 200 with at least one workstream row", "signal": "sidebar.workstreams"},
   "scope": "proxy", "proxy_of": "Desktop sidebar cold open (dashboard API reads only; excludes Desktop render)", "provider": "none",
   "cache": "cold", "metric": "latency", "statistic": "max", "unit": "ms", "target": 3000, "target_comparison": "lt",
   "workload": {"description": "deterministic synthetic Hermes home: Workstreams of Kanban cards (done Define and Builds with Changes, one Build blocked needs_input each) plus Decision Trail rows", "scale": {"workstreams": 177, "cards-per-workstream": 6, "trail-rows": 2000}},
   "environment": "Linux host, CPython 3.12+, fresh interpreter and home copy per sample, router import untimed, OS page cache not dropped",
   "samples": {"min": 10, "warmup": 1, "max_failures": 0, "timeout_ms": 30000},
   "probe": "tools/journeys/cold_sidebar_probe.py", "fixtures": []},
  {"id": "factonio.sidebar.cold.complete", "phase": "completion", "concurrency": 1,
   "trigger": "the owner opens the Factonio Desktop sidebar on a freshly started dashboard API",
   "end_boundary": {"description": "GET /status, every GET /v2/workstreams page listing every seeded workstream and GET /v2/inbox holding every seeded needs-you item, all 200", "signal": "sidebar.inbox"},
   "scope": "proxy", "proxy_of": "Desktop sidebar cold open (dashboard API reads only; excludes Desktop render)", "provider": "none",
   "cache": "cold", "metric": "latency", "statistic": "max", "unit": "ms", "target": 3000, "target_comparison": "lt",
   "workload": {"description": "deterministic synthetic Hermes home: Workstreams of Kanban cards (done Define and Builds with Changes, one Build blocked needs_input each) plus Decision Trail rows", "scale": {"workstreams": 177, "cards-per-workstream": 6, "trail-rows": 2000}},
   "environment": "Linux host, CPython 3.12+, fresh interpreter and home copy per sample, router import untimed, OS page cache not dropped",
   "samples": {"min": 10, "warmup": 1, "max_failures": 0, "timeout_ms": 30000},
   "probe": "tools/journeys/cold_sidebar_probe.py", "fixtures": []},
  {"id": "factonio.sidebar.cold.concurrent-batch", "phase": "completion", "concurrency": 8,
   "trigger": "8 sidebar clients open at once on a freshly started dashboard API",
   "end_boundary": {"description": "whole batch: every client's complete sidebar read set parsed, from the first request start to the last response; any failed response fails the batch", "signal": "sidebar.batch"},
   "scope": "proxy", "proxy_of": "Desktop sidebar cold open (dashboard API reads only; excludes Desktop render)", "provider": "none",
   "cache": "cold", "metric": "latency", "statistic": "max", "unit": "ms", "target": 3000, "target_comparison": "lt",
   "workload": {"description": "deterministic synthetic Hermes home: Workstreams of Kanban cards (done Define and Builds with Changes, one Build blocked needs_input each) plus Decision Trail rows", "scale": {"workstreams": 177, "cards-per-workstream": 6, "trail-rows": 2000}},
   "environment": "Linux host, CPython 3.12+, fresh interpreter and home copy per sample, router import untimed, OS page cache not dropped",
   "samples": {"min": 10, "warmup": 1, "max_failures": 0, "timeout_ms": 30000},
   "probe": "tools/journeys/cold_sidebar_probe.py", "fixtures": []}]}}
```

What the bound means:

- **Strictly under 3,000 ms, every sample.** `statistic: max` with `target_comparison: lt` fails a journey when any one of its 10 measured samples reaches 3,000 ms. It is never an average, a percentile or a first-result-only figure.
- **The whole batch counts.** One `concurrent-batch` sample is the wall time of 8 clients released together, from the first request start to the last parsed response. Any failed response fails that sample, and no failure is allowed.
- **Historical target.** The original bound is not an everyday gate in this Repository or a factory-wide default.
- **A synthetic proxy.** The probe times the dashboard API reads on a seeded home of 177 Workstreams, 6 cards each and 2,000 Decision Trail rows. It is a regression tripwire, neither a guarantee on a real board's history nor on Desktop rendering.

Reproduce it from a checkout whose Python imports Hermes and FastAPI:

```sh
python3 tools/journeys/cold_sidebar_probe.py --scale proposal --out "$TMPDIR/cold-sidebar.json"
```

`tests/test_journey_contracts.py` validates every JSON example on this page against the contract schema, and pins this sidebar example to `factonio-cold-sidebar.json`.
