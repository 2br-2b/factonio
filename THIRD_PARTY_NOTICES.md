# Third-Party Notices

Factonio adapts engineering patterns and instruction text from the third-party projects listed below. Their license notices are reproduced here as their licenses require.

## pstack

- Source: https://github.com/cursor/plugins/tree/main/pstack
- Author: Lauren Tan ([@poteto](https://x.com/poteto))
- License: MIT
- Used in: `src/factonio/setup/profile_setup.py` (worker execution contract) and the bundled phase skills under `skills/` (`define`, `implement`, `verify-diff`, `verify-blackbox`, `orchestrator`).
- Core adapted patterns:
  - Worker execution contract: the card's acceptance bar is the whole bar, autonomy on reversible choices, and no blocking on pre-existing base defects.
  - Define rigor: outcome-judged handoffs, evidence for consequential decisions, a Unit DAG of real dependencies, and failing bug repros.
  - Build discipline: the Attack the Premise circuit breaker, skeptical review-thread triage with prompt-injection hygiene, comment hygiene, and a short PR briefing template.
  - Verify and Merge Gate rigor: run-proven findings, blast-radius proof, base-vs-PR attribution, tri-state `pass`/`reject`/`inconclusive` Verdicts, the tiered Merge Gate, live merge readback, and `git patch-id` verdict continuity.
  - Observability, audit & liveness adaptations: `show-me-your-work` (the append-only `trail.db` Decision Trail), `ketchup` (decision-ready human handoffs), `/correct` (recurring-mistake mining, enforcement ladder and prove-it-fails rule), `worktree-audit.sh` (safety-bucketed worktree audit), and side-effect liveness (Watchdog progress beyond heartbeats).
  - Stacked PR & Verification Panel adaptations: stacked PR landing (`--onto` restacks via `factonio_restack_change`) and an opt-in multi-model Verification Panel (`rigor: high` Verify across distinct vendor families with fail-closed consensus via `factonio_evaluate_panel`).
- Wave 2 adapted patterns:
  - `show-me-your-work`: the append-only decision trail (`src/factonio/trail/`, `factonio_log_decision`, `hermes factonio trail`).
  - `ketchup`: decision-ready human handoff rules (`skills/orchestrator/SKILL.md`).
  - `/correct`: recurring-mistake mining, the enforcement ladder, and the prove-it-fails rule in the retro blueprint (`src/factonio/__init__.py`) and Verification Gap Analysis (`orchestrator.py`, `skills/define/SKILL.md`).
  - `worktree-audit.sh`: safety-bucketed worktree audit and opt-in pruning (`src/factonio/repos/worktrees.py`, `hermes factonio worktrees`).
  - side-effect liveness: watchdog progress detection beyond heartbeats (`src/factonio/runtime/watchdog.py`).
- Wave 3 adapted patterns:
  - `create-verification-skill`: the repo-local verification harness with `Launch` / `Doctor` / `Drive` / `Evidence` / `Cleanup` sections and a feature map (`harness.py`, `.factonio/verify.md` + `.factonio/harness.json`, `factonio_bootstrap_verify`, `hermes factonio harness init`), fed to Black-Box Verification (`orchestrator.py`, `skills/verify-behavior/SKILL.md`).
  - `maintain-verification-skill`: scheduled read-only feature-map drift audits that report `clean` / `stale` / `missing` and never edit product code (`audit_harness`, `hermes factonio harness audit`, the `harness-audit` blueprint in `src/factonio/__init__.py`).
  - stacked PR landing: `base_branch` / `stack_parent_change_id` implementation cards, true-base PR gate/merge, and clean-worktree `git rebase --onto` restacks with `git patch-id` verdict continuity (`src/factonio/repos/restack.py`, `orchestrator.py`, `factonio_restack_change`, `hermes factonio restack-change`).
  - multi-model review panel: opt-in `rigor="high"` verification that fans independent reviewers out across distinct vendor families and only passes on unanimous agreement, surfacing disagreements for escalation (`src/factonio/config/config.py` `resolve_verify_panel`, `orchestrator.py` `aggregate_panel_verdicts` / `evaluate_verification_panel`, `factonio_evaluate_panel`, `hermes factonio panel`).
- Wave 4 adapted patterns:
  - `create-verification-skill` proof step: `harness init --prove` runs Doctor, required hooks and an evidence-survives-cleanup probe and fails closed with rollback (`harness.py` `bootstrap_verify_harness(prove=True)`, `factonio_bootstrap_verify`, `hermes factonio harness init --prove`).
  - `maintain-verification-skill` live pass: read-only gate-loosening detection (`detect_harness_gate_loosening`, `harness check --base`), the `doc_drift` / `harness_gap` / `product_regression` drift rubric (`classify_harness_drift`, the `harness-audit` blueprint in `src/factonio/__init__.py`), and Black-Box user-POV preconditions plus the `verified-unreachable` reporting rule (`skills/verify-behavior/SKILL.md`).
  - gate integrity, `comment-sicko` `MUST KILL`, the blast-radius certainty ladder, and `dropped` hypothesis transparency in Diff Check reviews (`skills/verify-code/SKILL.md`).
  - tiered fix-round re-verification and a cross-model pre-handoff audit of the `show-me-your-work` trail (`skills/orchestrator/SKILL.md`, `src/factonio/trail/audit.py` `audit_trail_evidence`, `hermes factonio trail --audit`).
  - `/correct` Rule-to-Enforcer ledger with forced ladder promotion, rule pruning, and 1-commit-per-class hardening cards (`RETRO_BLUEPRINT_PROMPT` in `src/factonio/__init__.py`).
  - first-tick silent-start liveness check (`src/factonio/runtime/watchdog.py` `silent_start`, `initial_progress_minutes`).
  - PR shipping gate: owner-approval gates separated from CI, review-automation waits, single flake rerun, bot review triage with safe file-based replies and an ask-by-default risk boundary, tiered trunk drift, a stack-wide tier-major gate, and bottom-up stacked merge ordering (`src/factonio/repos/` `inspect_pr_gate` / `inspect_stack_gate` / `land_change`, `factonio_change_gate`, `factonio_land_change`, `hermes factonio change-gate --stack`, `skills/build/SKILL.md`, `skills/orchestrator/SKILL.md`).
- Wave 5 adapted patterns:
  - workstream modes: behavior-preserving `refactor`, `perf` with the `benchmark-checklist` (7 pre-optimization questions and 7 measurement mantras), and a read-only forensic `investigate` mode (`orchestrator` `WORKSTREAM_MODES` / `BENCHMARK_PRE_OPT_QUESTIONS` / `BENCHMARK_MEASUREMENT_MANTRAS` / `investigation_report_path`, `factonio_start`, `hermes factonio start`, `skills/define/SKILL.md`, `skills/verify-code/SKILL.md`, `skills/orchestrator/SKILL.md`).
  - `/arena` competing-candidate fan-out: opt-in parallel Definition or Design candidates across distinct vendor families with an independent judge that hand-grafts one canonical synthesis from every candidate's strengths and risks (`src/factonio/arena/arena.py` `spawn_arena` / `evaluate_arena`, `factonio_spawn_arena`, `factonio_evaluate_arena`, `hermes factonio arena`, `skills/orchestrator/SKILL.md` §1b).
  - institutional memory, crash pickup, and core principles: read-only cross-workstream recall of escapes, superseded dead ends, rejects/blocks, and related decisions injected into Definition cards (`src/factonio/trail/recall.py` `recall_decisions` / `src/factonio/trail/render.py` `render_recall_markdown`, `orchestrator.py` `start_workstream`, `hermes factonio trail --recall`), the crash-pickup protocol, the "No is an acceptable answer" pushback rule, and the *Build the Lever* / *Idempotency* / *Minimize Reader Load* principles (`skills/define/SKILL.md`, `skills/build/SKILL.md`, `skills/orchestrator/SKILL.md`).
  - `benny` issue intake, re-homed on Hermes (no Slack wiring or IDE glue): stop-the-line priority, an ownership/allowlist gate, open-issue/PR/active-workstream deduplication, `.factonio/` environment translation, a 2x independent fresh-state reproduction gate, and `verify-existing-fix` (2x before on base / 2x after on the exact PR head before any duplicate fix), with issue text treated strictly as untrusted data (`src/factonio/repos/issues.py`, `factonio_triage_issues`, `hermes factonio issues`, the `issue-intake` blueprint in `src/factonio/__init__.py`).
  - blind skill & model evals: sanitized, seeded `Candidate X` / `Candidate Y` A/B packets with a sealed unblinding key, Information Barrier transcript audits, skill prompt-bloat budgets, phase rubric scoring, and cross-vendor judge independence checks (`src/factonio/evals/eval_skills.py`, `tools/eval_skills.py`, `hermes factonio eval`).
  - formal-model sync and frozen visual baselines: `covers` / `sync_commit` / `bounds` / `mutation_proof` metadata on `formal_spec` hooks whose staleness fails closed, and the anti-shortcut rule that a failing visual check is never turned green by regenerating its baseline or loosening its threshold (`harness.py` `_audit_formal_invariants` / `detect_harness_gate_loosening`, `skills/verify-behavior/SKILL.md`, `skills/design/SKILL.md`). Repos run their own model checkers through hook commands; Factonio bundles none.

```text
MIT License

Copyright (c) 2026 Lauren Tan

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## ponytail

- Source: https://github.com/DietrichGebert/ponytail
- Author: Dietrich Gebert
- License: MIT
- Used in: the bundled Build skill (`skills/build/SKILL.md` and `skills/build/references/workflow-reference.md`).
- Adapted patterns:
  - scope before writing: list every place a change must reach and what it could break, and skip unrequested features, options, and abstractions.
  - the smallest-complete-change ladder: skip, reuse, stdlib/platform, installed dependency, one readable line, minimum working code.
  - minimal diff and root-cause discipline: no speculative abstractions, deletion over addition, fix the root cause once in shared code, keep error handling and validation when moving code.
  - explicit `shortcut: <the limit>, <when to upgrade>` comments for deliberate shortcuts.
  - the never-cut safety floor: trust-boundary validation, data-loss error handling, security, accessibility, and tests for new non-trivial logic.
  - residual risk and skipped checks stated in the PR briefing and completion summary.

```text
MIT License

Copyright (c) 2026 DietrichGebert

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## addyosmani/agent-skills

- Source: https://github.com/addyosmani/agent-skills
- Author: Addy Osmani
- License: MIT
- Used in: the bundled Define skill reference (`skills/define/references/api-and-client-design.md`), the Code Check `## API and Client Contract Audit` (`skills/verify-code/references/review-reference.md`), and the Behavior Check `## API and Client Behavioral Probes` (`skills/verify-behavior/references/harness-and-verdict-reference.md`).
- Adapted patterns:
  - `api-and-interface-design`: contract-first interface design, Hyrum's Law and the One-Version Rule, additive evolution, consistent error semantics, idempotency keys, and validation at the boundary.

```text
MIT License

Copyright (c) 2025 Addy Osmani

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## affaan-m/ECC

- Source: https://github.com/affaan-m/ECC
- Author: Affaan Mustafa
- License: MIT
- Used in: the bundled Define skill reference (`skills/define/references/api-and-client-design.md`), the Code Check `## API and Client Contract Audit` (`skills/verify-code/references/review-reference.md`), and the Behavior Check `## API and Client Behavioral Probes` (`skills/verify-behavior/references/harness-and-verdict-reference.md`).
- Adapted patterns:
  - `api-design` and `backend-patterns`: HTTP status semantics, a consistent response envelope, cursor vs. offset pagination, and batched queries instead of N+1 reads.

```text
MIT License

Copyright (c) 2026 Affaan Mustafa

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## wshobson/agents

- Source: https://github.com/wshobson/agents
- Author: Seth Hobson
- License: MIT
- Used in: the bundled Define skill reference (`skills/define/references/api-and-client-design.md`), the Code Check `## API and Client Contract Audit` (`skills/verify-code/references/review-reference.md`), and the Behavior Check `## API and Client Behavioral Probes` (`skills/verify-behavior/references/harness-and-verdict-reference.md`).
- Adapted patterns:
  - `api-design-principles` and `backend-architect`: resource-oriented endpoints, pagination metadata, idempotent methods, and backward-compatible API evolution.

```text
MIT License

Copyright (c) 2024 Seth Hobson

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## vercel-labs/agent-skills

- Source: https://github.com/vercel-labs/agent-skills
- Author: Vercel
- License: MIT
- Used in: the bundled Define skill reference (`skills/define/references/api-and-client-design.md`), the Code Check `## API and Client Contract Audit` (`skills/verify-code/references/review-reference.md`), and the Behavior Check `## API and Client Behavioral Probes` (`skills/verify-behavior/references/harness-and-verdict-reference.md`).
- Adapted patterns:
  - `react-best-practices` (MIT declared in the skill frontmatter): eliminating client request waterfalls, deduplicating concurrent reads, and fetching compact data for what is rendered.

```text
MIT License

Copyright (c) Vercel

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## expo/skills

- Source: https://github.com/expo/skills
- Author: 650 Industries, Inc. (aka Expo)
- License: MIT
- Used in: the bundled Define skill reference (`skills/define/references/api-and-client-design.md`), the Code Check `## API and Client Contract Audit` (`skills/verify-code/references/review-reference.md`), and the Behavior Check `## API and Client Behavioral Probes` (`skills/verify-behavior/references/harness-and-verdict-reference.md`).
- Adapted patterns:
  - `expo-data-fetching`: loading, error, empty, and content screen states, request cancellation with `AbortController`, and keeping server cache apart from local UI state.

```text
MIT License

Copyright (c) 2025-present 650 Industries, Inc. (aka Expo)

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## mattpocock/skills

- Source: https://github.com/mattpocock/skills at commit `3216582` (`skills/productivity/writing-for-agents`)
- Author: Matt Pocock
- License: MIT
- Used in: the bundled Define skill (`skills/define/SKILL.md`).
- Adapted patterns:
  - `writing-for-agents`: a completion criterion ending each step, rules stated as their positive target behaviour instead of a bare prohibition, and pruning instruction text the reader already has.

```text
MIT License

Copyright (c) 2026 Matt Pocock

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
