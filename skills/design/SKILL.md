---
name: design
description: "Use inside a Factonio Design Kanban Card to produce the binding UI/UX design (DESIGN.md, self-contained HTML previews, rendered screenshots) via pure-Hermes prototyping or interactive Claude Design (/design). Do not use for writing production code or opening pull requests."
license: MIT
---

# Factonio Design Phase

## When to Use

- Preloaded on `[design]` Kanban Cards when a Workstream touches user-facing UI. The Card's `Design provider` is `hermes` (pure-Hermes HTML/CSS prototyping, verified in a browser) or `claude-design` (interactive Claude Code `/design` in a PTY).
- Do not use to edit Repository production code, commit changes, or open pull requests. Non-visual implementation and production QA stay with Build and Verify.
- Templates, Claude Design PTY commands, the completion schema, optional craft heuristics and two worked examples live in [references/design-reference.md](references/design-reference.md) (`skill_view(name="factonio:design", file_path="references/design-reference.md")`).

## Information Barrier

- Read only the target Repository files, `spec.md`, and the Design Brief on this Card.
- Never search for, open, or reference any `holdout/` directory. Keeping Holdouts out of Design and Build preserves independent Behavior Check.

## Outcome

Design is done when the owner can approve the smallest faithful design and Build can implement it without guessing a material UX decision. Scale the work to visual impact and uncertainty: a spacing or token fix needs one preview and a few lines; a new interactive flow needs every changed interaction and meaningful state. The method and order are yours; each step names a required output.

## Core Principles

- **Code holds facts (target Repository first):** discover and obey the Repository's design system, tokens, shared components, nearby screens and conventions; cite Repository paths instead of copying raw values; use universal defaults only where the Repository is silent.
- **Reuse before invention:** extend what exists; compose anything new from shared primitives.
- **Product-native language:** name each concept with the word the product already uses, everywhere it appears; no internal jargon or ids in user-facing text.
- **Evidence over ritual:** a state or viewport counts as checked only when you saw it rendered; say what you did not check.

## Procedure

### 1. Write the Binding `DESIGN.md`

Write a concise `<design_dir>/DESIGN.md`; Build treats it as binding. Cover what the change touches:

- **User path:** entry, what is shown, each action and where it leads; or `Flow unchanged` with one line on why.
- **Changed interactions:** every control the change adds or alters and what it does; no control that does nothing.
- **Meaningful states:** each state the change makes reachable (for example loading, empty, error, disabled, success), rendered in a preview. Unreachable states need no entry.
- **Responsive and accessibility behavior:** how the layout adapts from desktop to narrow width; keyboard and focus order, accessible names, contrast in every supported theme.
- **Design system fit:** the token, component and nearby-screen paths reused or extended, and why anything new is new.
- **Owner constraints and measurements:** each explicit constraint from the owner or `spec.md` (widths, sizes, limits, copy) with its value and how the design meets it.
- **Acceptance Criteria -> Behavior Map** (observable behavior Build and both checks can test) and **Non-Goals**.
- **Previews and screenshots:** every preview and screenshot path.

**Material ambiguity:** when the Repository and `spec.md` cannot settle a product or UX choice that changes the design, call `kanban_block(kind="needs_input", ...)` with one focused question and a recommended option; never guess or silently design both branches.

### 2. Run the Configured Design Provider

Previews are self-contained static HTML under `<design_dir>` (for example `preview.html`): no external CDN, assets or build step; realistic sample data; Repository tokens as CSS variables; every meaningful state reachable; light/dark when the Repository supports both.

#### `hermes` Provider (Pure-Hermes Prototyping)

Author `DESIGN.md` and the previews directly in `<design_dir>`; the Card is the brief, so write no separate brief file.

#### `claude-design` Provider (Interactive Claude Code `/design`)

Headless `claude -p` never designs, so drive an interactive Session in a PTY (exact hooks JSON and commands are in the reference):

1. Write `<design_dir>/.claude-hooks.json` (Stop/Notification → `<design_dir>/.claude-events`) and launch `claude --effort medium` (never `high`) with `background=true, pty=true`.
2. Drive prompts with `process_manage`, sending `"\r"` as a separate write: accept folder trust, then run `/design consent`. On a 403 or `/design-login` prompt, never guess credentials; `kanban_block(kind="needs_input", ...)` and exit cleanly.
3. The external Session cannot read this Card: hand off the request, constraints and required outputs in `<design_dir>/.design-brief.md`, submit `/design Follow the brief in <design_dir>/.design-brief.md exactly. ...`, supervise via the events file with `kanban_heartbeat`, and escalate product ambiguity via `needs_input`.
4. Export `DESIGN.md`, previews, and assets into `<design_dir>`; capture the `claude.ai/artifact/<id>` URL.
5. Verify the transcript under `~/.claude/projects/` contains `<command-name>/design</command-name>` and `"entrypoint":"cli"`, then send `/exit` and confirm the process ended.
6. Fill in any required output the provider left out.

### 2b. Arena Judge Mode (Multi-Variant HTML Switcher)

When the Card is an `/arena` Design judge (`role=judge`, `target=design`):

1. Read every candidate design directory listed on the Card, still strictly without `holdout/` access.
2. Hand-graft canonical `<design_dir>/DESIGN.md` from the strongest candidate material, ending with `## Arena Synthesis`.
3. Emit ONE self-contained zero-build static `<design_dir>/preview.html` multi-variant switcher: pure HTML/CSS with inline vanilla JS, host theme tokens, and no external CDN, assets, or build step. It lets the reviewer toggle Candidate A / Candidate B / ... / Synthesis (labeled by slot and vendor) and a side-by-side comparison in a single view.
4. Verify every switcher state in `browser_exec` + `vision_analyze` (§3) and list `preview.html` in `preview_files`.

### 3. Verify Rendered Output

1. Render each preview in `browser_exec`, save PNGs into `<design_dir>/` (e.g. `preview-desktop.png`, `preview-narrow.png`), and inspect them with `vision_analyze`. Responsive UI needs **desktop and narrow** renders; a fixed-width surface needs one, with the reason in `DESIGN.md`.
2. Judge the rendered images, not the HTML source: clipping, overlap, contrast, layout shift, emphasis and copy. After a fix, re-render and re-inspect the affected renders.
3. Report honestly in `self_audit`: the states and viewports you saw rendered, and each one you did not check.
4. Confirm `git status` in `<repo_path>` is clean (zero uncommitted edits left in the Repository).

### 3b. Frozen Visual Baselines and Formal Invariants

- **Approved previews become frozen baselines.** When the Repository declares a `visual_diff` hook in `.factonio/harness.json`, name in `DESIGN.md` which screenshots become its `baseline_paths` (`frozen_baseline: true`). Later Phases never regenerate them (`--update-snapshots`, `-u`, `UPDATE_SNAPSHOTS=1`) or loosen thresholds; `harness check` flags that as Gate Loosening. Changing a baseline needs a new Design round.
- **Formal specs:** when a design fixes a state machine a `formal_spec` hook models, record its `covers` globs and `bounds` in `DESIGN.md`; whoever re-proves the model sets `sync_commit`.

### 4. Complete the Card

Call `kanban_complete` with a concise `summary` and `metadata`: `phase: "design"`, `provider_used`, `design_dir`, `design_doc`, `artifact_url` (or null), `preview_files`, `screenshots`, `self_audit` (checked / not-checked states and viewports), and `approval_policy`. The full schema is in the reference. With `approval_policy: ask`, Build waits for the owner's explicit approval; the approved `design/` then binds Build.

## Error Handling

- **Claude CLI missing or unauthenticated in `claude-design` mode:** never fake artifacts; block with `needs_input` naming the prerequisite or recommending `design_provider: hermes`.
- **Interactive Session stalls (>15 min, no log progress):** send one lone `"\r"`; if still idle, exit, Retry once, then escalate via `needs_input`.
- **Material ambiguity:** block with `needs_input` (one question + recommended option); never guess.
- **Rendered preview shows a defect:** fix and re-render before `kanban_complete`; never hand off unverified mockups.
