---
name: verify-formal
description: "Use inside a Factonio Formal Check Card (or a rigor: high / opt-in formal_spec upkeep pass) to author, model-check and maintain Quint or TLA+ models of covered code, replay real JSONL boundary traces against them, translate counterexamples, and run the 4-way formal drift maintenance loop. Never read Holdouts."
license: MIT
---

# Factonio Formal Check

Prove that the promises a Repository makes about a stateful core (consensus, lifecycles, gates) hold in a small formal model, that the model matches what the real code does, and that the model stays honest as the code changes.

## When to Use

- A `formal_spec` hook is being authored, is stale (`stale_formal_specs` in `hermes factonio harness audit`), or its `sync_commit` must advance.
- The Card or Specification opts into formal modeling, or the Repository runs `rigor: high` for a stateful core.
- Do not use for UI, prose-only scenarios, or code whose behavior is fully pinned by examples and property tests.

## Information Barrier

- Read `spec.md` (if linked), `.factonio/` (`harness.json`, `verify.md`, `formal/`), the files a `formal_spec` hook `covers`, and their git history.
- Never search for, open, or read any `holdout/` directory. Holdouts belong exclusively to Behavior Check; a model derived from them would leak them into the gate.

## 1. Author the Model

1. **Pick the promise, not the code.** Write down the 3-7 safety properties the covered code promises (e.g. "only `pass` sets `merge_allowed`", "a pass needs >= 2 vendors"). Each becomes an invariant; combine them in one `safety_inv`.
2. **Quint by default** (Node 22, no Java): put `.factonio/formal/<name>.qnt` next to the code's promise. Model state as `var`s that mirror observable outputs, one `action` per real transition (`init`, `add_lane(...)`, ...), plus `step` (nondeterministic choice) and `stutter` (all vars unchanged). Parameterized actions need an explicit `: bool =` return type in Quint 0.35.
   **Opt-in TLA+ (`backend: "tlc"`):** when the Repository already uses TLC, set `"backend": "tlc"` in the trace config (omitted means `quint`): a `.tla` spec whose stem equals `module`, optional `init` / `next` (default `Init` / `Next`), and the TLA+ tools from `$FACTONIO_TLA2TOOLS_JAR` with `java` on `PATH` (SANY parse, bounded TLC simulation, then trace replay). Same hook contract and exit codes (`0` pass, `1` violation or rejected trace, `2` unrunnable); see the reference.
   **Dedicated verifiers:** when the Repository already proves code with Kani, CBMC or Lean 4, gate it with an exit-code-only `formal_spec` hook (no `trace_config`); see [references/verifiers.md](references/verifiers.md).
3. **Bound it explicitly:** small domains (<= 4 lanes, 3-4 vendor names) and `--max-steps 8 --max-samples 500`. Record the bounds in the hook's `bounds` (one line) so reviewers know what was not explored.
4. **Run it with the pinned toolchain** (`--backend typescript`: zero Java/Apalache, zero binary download):
   ```bash
   npx --yes @informalsystems/quint@0.35.0 typecheck .factonio/formal/<name>.qnt
   npx --yes @informalsystems/quint@0.35.0 run --backend typescript --max-samples 500 --max-steps 8 --seed 42 --invariant safety_inv .factonio/formal/<name>.qnt
   ```
   **TLC (`backend: "tlc"`):** model-check with the trace checker and no trace (no `--trace`, `$FACTONIO_FORMAL_TRACE_JSONL` unset): SANY parse plus bounded TLC simulation over the config's `max_samples` / `max_steps` / `seed`, using `$FACTONIO_TLA2TOOLS_JAR` and `java`; e.g. Factonio's own checker:
   ```bash
   python3 tools/formal_trace_check.py --config .factonio/formal/<name>_trace.json --json
   ```
5. **Prove the model can fail (`mutation_proof`).** Commit a deliberately broken variant `<name>_broken.qnt` that weakens exactly one promise (e.g. `lc >= 1 and vc >= 1` instead of `>= 2`). Its model check must exit nonzero with `Invariant violated`; a broken variant that passes means the invariant is vacuous.
   For TLC, commit `<name>_broken.tla` (module `<name>_broken`) and run the step 4 TLC command with `--spec .factonio/formal/<name>_broken.tla --module <name>_broken`: it must exit `1` (TLC invariant violation, exit `12`); exit `2` is unrunnable, not a proof.
6. **Bind the model to real code with a trace.** Emit schema-v1 JSONL boundary traces from the real implementation (one record per transition with the observed state) and replay them against the model; see [references/quint-trace-reference.md](references/quint-trace-reference.md) for the schema, the trace config and the commands. A model that never replays real traces only proves itself.
7. **Register the hook** in `.factonio/harness.json` (mirrored in `verify.md`; the command below is e.g. Factonio's own checker):
   ```json
   {"name": "<name>-formal", "kind": "formal_spec", "optional": false,
    "command": "python3 tools/formal_trace_check.py --config .factonio/formal/<name>_trace.json --self-trace-panel --json",
    "covers": ["<covered file>"], "sync_commit": "<full sha the model was proven against>",
    "covered_sha256": "<live_covered_sha256 from harness check --json>",
    "bounds": "<one-line bounds>", "trace_config": ".factonio/formal/<name>_trace.json",
    "mutation_proof": {"command": "<model check of <name>_broken.qnt, must exit nonzero>"}}
   ```
   Add a `sensitivity_probes` entry whose negative command replays a deliberately invalid trace, then prove it: `hermes factonio harness init <repo> --force --prove` records the `mutation_proof` and probe receipts.

## 2. Counterexample UX

When the model check or a replay fails, never paste raw Quint output as the finding. Translate it:

1. **Plain-English steps:** number each state transition the counterexample takes ("1. empty panel; 2. one `openai` lane passes; 3. consensus becomes `pass` with 1 vendor") and name the invariant it breaks.
2. **Compact statechart:** a Mermaid `stateDiagram-v2` with only the states and transitions of that counterexample:
   ```mermaid
   stateDiagram-v2
     [*] --> Empty: init
     Empty --> OneLane: add_lane(openai, done, pass)
     OneLane --> Violation: consensus = pass, vendors = 1
   ```
3. **Mandatory live replay:** before calling a counterexample a product bug, drive the same steps through the real code (a unit-level call or the CLI) and record the observed output. Only a counterexample the real code reproduces is a product bug; one the code does not reproduce is model drift.

## 3. Formal Drift Maintenance Loop

Run this whenever covered files changed since `sync_commit` or no longer match `covered_sha256` (the hook fails closed as stale until it is done).

1. Read each covered-file diff: `git log -p <sync_commit>..HEAD -- <covers>`.
2. Classify every change into exactly one of 4 classes:
   - `no_effect`: refactors, logging, docs; no promised behavior changed.
   - `model_drifted`: the code legitimately changed behavior the model encodes; the model is now wrong.
   - `intentional_promise_change`: the product deliberately changed a promise; requires `evidence` (Specification line, issue, PR, decision id). No evidence means it is not intentional: reclassify it.
   - `bug_candidate`: the code now violates a promise the model still states. It is a product bug only after live replay against real code reproduces it.
3. **Update the model from code before rerunning** (for `model_drifted` / `intentional_promise_change`): edit actions and invariants to match the code and evidence, never to silence a failing check.
4. **Re-prove:** rerun the model check and trace replay (must pass), and the broken variant (must still fail nonzero); update the broken variant when the promise itself moved.
5. **Report model drift and product bugs separately:** model drift is a Harness update (one commit to `.factonio/formal/`); each confirmed `bug_candidate` is a product bug for a scoped `[build]` fix Card. Never advance `sync_commit` past a `bug_candidate`.
6. **Advance `sync_commit` only after the proof passes** (zero bug candidates, model updated from code, model check + broken variant + trace replay all green). `formal_verification.classify_formal_drift` encodes this gate; its `can_advance_sync_commit` must be `true`. With `covered_sha256`, set it to the `live_covered_sha256` that `hermes factonio harness check . --json` reports in the same commit (squash-safe: freshness compares content, never `sync_commit`).

Gate integrity: removing or downgrading a required `formal_spec`, dropping a `covers` glob, or changing / removing a committed `trace_config` is flagged as `gate_loosening.loosened_formal_hooks`. Never weaken the hook to make drift disappear.

## Output Format

```json
{
  "phase": "verify-formal",
  "verdict": "pass | reject | inconclusive",
  "spec": ".factonio/formal/<name>.qnt",
  "head_sha": "<40-char commit sha>",
  "model_check": {"ok": true, "invariants": ["safety_inv"]},
  "mutation_proof": {"ok": true, "exit_code": 1},
  "trace_validation": {"ok": true, "trace_count": 5, "record_count": 19},
  "drift": {"counts": {"no_effect": 0, "model_drifted": 0, "intentional_promise_change": 0, "bug_candidate": 0},
            "can_advance_sync_commit": true},
  "model_drift_items": [],
  "product_bugs": [],
  "counterexamples": [{"steps": ["..."], "mermaid": "stateDiagram-v2 ...", "replayed_against_code": true}],
  "disclosed_limits": ["bounds: <= 4 lanes"]
}
```

## Error Handling

- **Quint or TLC unrunnable** (`npx` / `java` missing, unset `$FACTONIO_TLA2TOOLS_JAR`, exit `126` / `127`, timeout): `inconclusive` with the exact command and output; never `pass`.
- **Broken variant passes:** the invariant is vacuous: `reject` and strengthen the invariant.
- **Trace replay fails:** decide model drift vs product bug with a live replay before reporting; never edit the trace to match the model.
