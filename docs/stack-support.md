# Stack support

Which checks Factonio runs per stack, and how other stacks adopt a Repository's own checks.

**[← README](../README.md)** · [Configuration](configuration.md) · [Pipeline](pipeline.md)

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
| Fast Setup & CoW Caches ([recipes](configuration.md#fast-setup-recipes)) | uv clone | bun CoW | Go caches | sccache |
| Formal Trace Starters | `--stack python` | `--stack js_ts` | `--stack go` | `--stack rust` |
| O11y Tracing — `o11y_check` | `opentelemetry-python`, `otel_traces`, `--stack python` | `opentelemetry-js`, `otel_traces`, `--stack js_ts` | `opentelemetry-go`, `otel_traces`, `--stack go` | `opentelemetry-rust`, `otel_traces`, `--stack rust` |
| Feature Flag Signals (`flag_audit`) | `openfeature`, `launchdarkly`, `unleash`, `flagsmith`, `growthbook` | `openfeature`, `launchdarkly`, `unleash`, `flagsmith`, `growthbook` | `openfeature`, `launchdarkly`, `unleash`, `flagsmith`, `growthbook` | `openfeature`, `launchdarkly`, `unleash`, `flagsmith` |

**Adopt-First fallback:** `cpp`, `dotnet`, `elixir`, `generic`, `jvm`, `php`, `ruby` adopt your checks ([Stack Packs](configuration.md#stack-packs)).
