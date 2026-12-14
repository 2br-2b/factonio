# AGENTS.md

- Before proposing or scoping features, read [goals and non-goals](docs/PRODUCT.md).
- Before adding or changing guidance (skills, prompts, Cards, worker SOUL, rubrics), apply [outcomes over methods](docs/PRODUCT.md#outcomes-over-methods).
- Keep changes scoped; prefer small, fail-closed contracts over complex parsers; never weaken assertions.
- `desktop/plugin.js` is generated from `src/desktop/**`: edit `src/desktop/**` and run `bun run build:desktop`.
- Do not edit `.factonio/harness.json` or `.factonio/verify.md` on routine changes.
- Architecture: read `docs/ARCHITECTURE.md` (C4 L1/L2) first; run `python3 tools/generate_arch_map.py [--focus <component> | --json]` before planning or making cross-module/layer changes (never commit `--out` files; `architecture-map*` paths are gitignored).
- One Domain Core: `src/factonio/` and the `dashboard/` projections own all domain logic, policy and validation; `src/desktop/pure/` holds presentation helpers only. Never mirror backend Python logic in TypeScript; add a server projection instead.

## Checks

```bash
python3 tools/run_tests.py
python3 -W error -m compileall -q .
uvx ruff check .
uvx mypy
node --check desktop/plugin.js
bun run build:desktop -- --check
bun run desktop:typecheck && bun run desktop:lint && bun run desktop:arch && bun run desktop:test && bun run desktop:health && bun run desktop:mutation
python3 tools/check_repo_integrity.py
python3 -S tools/generate_arch_map.py --no-desktop --json >/dev/null
```
