# Quint Trace Reference (`factonio:verify-formal`)

## JSONL boundary trace (schema v1)

One JSON object per non-blank UTF-8 line, emitted by any language at the code boundary:

```json
{"seq": 1, "trace_id": "two_vendor_pass", "event": "init", "state": {"lane_count": 0, "consensus": "inconclusive"}}
{"seq": 2, "trace_id": "two_vendor_pass", "event": "add_lane", "args": {"vendor": "openai", "status": "done", "bucket": "pass"}, "state": {"lane_count": 1}}
```

| Key | Rule |
| --- | --- |
| `seq` | Required integer `>= 1` (never a bool), exactly `1, 2, 3, ...` per `trace_id`. |
| `event` | Required Quint identifier; must be a key of the config's `event_actions`. The first event of every trace is `init`. |
| `state` | Required object; keys must be config `state_vars`. Only the keys present are asserted. |
| `args` | Optional object; its keys must equal `event_actions[event]` exactly. |
| `trace_id` | Optional (default `default`); `[A-Za-z0-9_][A-Za-z0-9_.:-]{0,127}`. Traces may interleave. |
| `ts` | Optional string (<= 64 chars), ignored by the replay. |

Fail closed (`formal_verification.parse_and_validate_trace` raises `ValueError`) on: empty input, invalid JSON, a non-object line, unknown or missing keys, bad or out-of-order `seq`, unsafe identifiers, `NaN` / `Infinity` / overflowing numbers, control characters, a line over `TRACE_MAX_LINE_BYTES` (65,536), more than `TRACE_MAX_RECORDS` (2,000) records, unknown events, mismatched `args`, or unknown `state` keys. Values replayed into Quint must be bools, ints, quote-free strings, or homogeneous lists of them (`set_vars` render as `Set(...)`).

## Trace config

```json
{
  "schema_version": 1,
  "spec_path": ".factonio/formal/panel_consensus.qnt",
  "module": "panel_consensus",
  "invariants": ["safety_inv"],
  "stutter_action": "stutter",
  "state_vars": ["lane_count", "known_vendors", "consensus", "merge_allowed"],
  "set_vars": ["known_vendors"],
  "event_actions": {"init": [], "add_lane": ["vendor", "status", "bucket"], "resolve_pending_lane": ["bucket"]},
  "max_samples": 500, "max_steps": 8, "seed": 42
}
```

`spec_path` is a canonical Repository-relative `.qnt` path (no leading/trailing `/`, `./`, `//`, `\`, `..`, globs or whitespace); every name is a Quint identifier; `set_vars` is a subset of `state_vars`; `init` takes no args; bounds are positive integers (`seed >= 0`). Each event name is the Quint action it replays, with args passed positionally in the declared order.

## Generated replay

`formal_verification.generate_quint_trace_replay` writes one test per trace; every recorded state and every invariant is asserted after `init` and after each transition. A forbidden state fails with `QNT508 Assertion failed`; a transition the model does not allow fails with `QNT513 Cannot continue in 'then'`.

```quint
module _factonio_trace_replay {
  import panel_consensus.* from "./panel_consensus"

  // trace_id: two_vendor_pass
  run trace_1_Test = init
      .then(all { assert(lane_count == 0), assert(safety_inv), stutter })
      .then(add_lane("openai", "done", "pass"))
      .then(all { assert(lane_count == 1), assert(safety_inv), stutter })
}
```

## Commands

Factonio's own dogfood commands (another Repository wraps the same checks in its `formal_spec` hook):

```bash
# Model check + replay 5 real traces emitted from verification.aggregate_panel_verdicts (exit 0)
python3 tools/formal_trace_check.py --config .factonio/formal/panel_consensus_trace.json --self-trace-panel --json
# Negative controls (exit 1): broken model variant, forbidden trace
python3 tools/formal_trace_check.py --config .factonio/formal/panel_consensus_trace.json --spec .factonio/formal/panel_consensus_broken.qnt --module panel_consensus_broken --json
python3 tools/formal_trace_check.py --config .factonio/formal/panel_consensus_trace.json --skip-model-check --trace .factonio/formal/panel_consensus_invalid_trace.jsonl --json
# Emit the real traces for CI, then replay them through the harness
python3 tools/formal_trace_check.py --emit-panel-trace "$RUNNER_TEMP/factonio-formal/panel_trace.jsonl"
hermes factonio harness verify-trace . --config .factonio/formal/panel_consensus_trace.json --trace "$RUNNER_TEMP/factonio-formal/panel_trace.jsonl" --json
```

`tools/formal_trace_check.py` runs `parse -> typecheck -> run -> test` in a `factonio-quint-*` temp dir (removed afterwards; the checkout is never written). Trace source precedence: `--trace`, then `$FACTONIO_FORMAL_TRACE_JSONL`, then `--self-trace-panel`. The `formal_spec` hook receives its `trace_config` as `$FACTONIO_FORMAL_TRACE_CONFIG` (also the tool's default `--config`). Exit `0` pass, `1` model / trace violation or invalid JSONL, `2` invalid arguments / config or an unrunnable verifier (`126` / `127` / timeout). The same replay is `factonio_bootstrap_verify(action="verify-trace", config_path=..., trace_path=...)`.

## TLC backend (`backend: "tlc"`)

The trace config's optional `backend` selects the Formal Backend: `quint` (default when omitted, every config above) or the opt-in `tlc`. A `tlc` config takes the same `invariants`, `state_vars`, `set_vars`, `event_actions`, `max_samples`, `max_steps` and `seed`, plus optional `init` / `next` (TLA+ operator names, default `Init` / `Next`); it has no `stutter_action`.

```json
{
  "schema_version": 1, "backend": "tlc",
  "spec_path": ".factonio/formal/counter.tla", "module": "counter", "init": "Init", "next": "Next",
  "invariants": ["TypeOK"], "state_vars": ["count"], "event_actions": {"init": [], "Inc": []},
  "max_samples": 500, "max_steps": 8, "seed": 42
}
```

- `spec_path` is a `.tla` file whose stem equals `module`; identifiers are TLA+ identifiers (no reserved words, no `_ft_` prefix).
- Tools: `$FACTONIO_TLA2TOOLS_JAR` must be an absolute path to `tla2tools.jar` and `java` must be on `PATH`; Factonio never downloads either.
- Steps `sany` (parse), `tlc` (bounded simulation: `-simulate num=<max_samples> -depth <max_steps> -seed <seed>` checking every invariant) and `replay` (one TLC run per JSONL trace through a generated replay module). The receipt's `backend` is `"tlc"`.
- Fail closed: a diverging trace (TLC deadlock, exit 11), an invariant violation (exit 12), any other non-zero exit, or a replay whose output lacks `<n> distinct states found` with `n` at least the trace's record count (the recorded `init` matches no initial state) rejects the trace (tool exit `1`). An unset, relative, missing or non-regular-file jar, a missing `java` (`126` / `127`) or a timeout is unrunnable (tool exit `2`). Malformed trace contents (schema or literal errors) are rejected before any process starts; a missing or unreadable trace file still runs `sany` / `tlc` (unless `--skip-model-check`) and then fails as an invalid trace (exit `1`); an unrunnable jar exits `2`.
- Files are staged in a throwaway `factonio-tlc-*` temp dir (TLC writes `*_TTrace_*.tla` into its working directory); the checkout is never written.
- Model check without a trace (no `--trace`, `$FACTONIO_FORMAL_TRACE_JSONL` unset): SANY parse plus the bounded TLC simulation, e.g. `python3 tools/formal_trace_check.py --config .factonio/formal/<name>_trace.json --json`.
- Broken variant (`mutation_proof`): commit `<name>_broken.tla` (module `<name>_broken`) and run that command with `--spec .factonio/formal/<name>_broken.tla --module <name>_broken`: it must exit `1` (TLC invariant violation, exit `12`); exit `2` is unrunnable, not a proof.

## Drift classifier

`formal_verification.classify_formal_drift(changes, model_updated_from_code=..., model_check_passed=..., reproved_mutation_ok=..., trace_validation_passed=...)` takes `[{file, classification, summary, evidence?, replayed_against_code?}]` and returns `counts`, `model_drift_items`, `bug_candidate_items` (each with `confirmed_product_bug`), `unreplayed_bug_candidates`, `model_update_required`, `can_advance_sync_commit` and `blocking_reasons`.

## Commit provenance: `verified_commit` vs `sync_commit`

- `mutation_proof.verified_commit` and `sensitivity_probes[*].verified_commit` are provenance receipts: the commit a proof last ran at. A squash merge may leave them unreachable (the pre-squash branch commit is gone); `harness check` and `harness audit` stay valid because receipts are never resolved.
- `covered_sha256` (optional, recommended) makes freshness squash-safe: sha256 over `path NUL mode NUL sha256(content) LF` for every covered path (sorted by UTF-8 bytes; mode `100644` / `100755` / `120000`, a symlink's content is its target). The spec is fresh iff the live digest equals it, in the checkout and at a commit; `sync_commit` is then provenance only and never resolved. Every `formal_invariants.invariants[]` entry of `harness check --json` / `harness audit --json` reports `covered_sha256` and `live_covered_sha256`; after re-proving, copy the live value.
- Without `covered_sha256`, `sync_commit` is a live contract: it must resolve to a reachable commit, or `harness check` fails closed (`valid: false`, `unresolved_sync_commits`) and `harness audit` reports `drifted: true` / `harness_gap`. After a covered file changes, advance `sync_commit` to the commit that finalized it, as the PR's final Harness commit, and merge with a merge commit (not squash) so it stays reachable.
- Mechanical Checks (`harness run-mechanical-checks`) need `formal_specs_in_sync`, so a stale spec or an unresolved `sync_commit` also blocks the single-card fast path.
