# Design Phase Reference (`factonio:design`)

Long-form companion to `skills/design/SKILL.md`. The skill holds the binding outcome; this file holds templates, exact commands, the completion schema, optional craft heuristics, and two worked examples. Everything here is Repository-agnostic: the target Repository's own design system, tokens, components and nearby screens win over any default below.

## Information Barrier Reminder

Design reads only the target Repository, `spec.md`, and the Design Brief on the Card. Never search for, open, or reference any `holdout/` directory, and never paste hidden-scenario content into `DESIGN.md`, `.design-brief.md`, previews, or completion metadata.

## Required Outputs

| Output | Required when |
| --- | --- |
| `<design_dir>/DESIGN.md` (binding) | always |
| Self-contained static HTML preview(s) under `<design_dir>` | always |
| Rendered screenshots inspected with `vision_analyze` | always; desktop **and** narrow for responsive UI |
| Changed interactions | the change adds or alters a control |
| Meaningful states | the change makes the state reachable |
| Responsive and accessibility behavior | always for user-facing UI |
| Owner constraints and measurements | the owner or `spec.md` states one |
| `self_audit` with checked and not-checked states | always |
| `artifact_url` | `claude-design` ran |
| `<design_dir>/.design-brief.md` | `claude-design` only (the external Session cannot read the Card) |

Scale each section to the change: a token fix states the token, the one affected surface and its screenshot; a new interactive flow states the path, every changed control and each reachable state. Leave out sections the change does not touch; no placeholder rows for unreachable states.

## `claude-design` Provider PTY Procedure

Headless `claude -p` only manages `/design` access and never designs, so drive an interactive Claude Code Session inside a PTY. Prerequisite: the `claude` CLI on `PATH`, signed in to Claude Design on this host.

1. Create `<design_dir>/.claude-hooks.json` so turn completion and prompts write to `<design_dir>/.claude-events`:
   ```json
   {
     "hooks": {
       "Stop": [{"hooks": [{"type": "command", "command": "echo stop >> \"<design_dir>/.claude-events\""}]}],
       "Notification": [{"hooks": [{"type": "command", "command": "echo notify >> \"<design_dir>/.claude-events\""}]}]
     }
   }
   ```
2. Launch Claude Code with `--effort medium` (never `high`, which multiplies round latency):
   ```text
   terminal(
     command="cd <repo_path> && claude --model claude-opus-5-5 --effort medium --settings <design_dir>/.claude-hooks.json --dangerously-skip-permissions",
     background=true,
     pty=true
   )
   ```
3. Step through prompts with `process_manage`, reading the log before each input and always sending `"\r"` as a separate write after typed text:
   - **Folder trust dialog:** send `"\u001b[B"` then `"\r"` if prompted.
   - **Design consent:** send `"/design consent"` then `"\r"`, and wait for access granted.
   - **Login required (403 or `/design-login`):** never guess credentials or ask for OAuth codes in chat. Call `kanban_block(kind="needs_input", reason="Claude Design requires interactive /design-login on this host; complete login and unblock.")` and exit cleanly.
4. Write the handoff brief (template below), then submit the design turn: send `"/design Follow the brief in <design_dir>/.design-brief.md exactly. Export DESIGN.md and self-contained static HTML previews into <design_dir>."` then `"\r"`.
5. Supervise via the events file: `: > <design_dir>/.claude-events` before each turn, wait up to 390s for non-empty output, call `kanban_heartbeat` on each wait, and inspect `process_manage(action="log")` on wake. Answer routine permission/read prompts; escalate product ambiguity via `kanban_block(kind="needs_input", reason=...)`.
6. Pull or export the design artifacts (`DESIGN.md`, static HTML previews, assets) into `<design_dir>` and capture the `claude.ai/artifact/<id>` URL.
7. Verify proof before accepting: the Session transcript under `~/.claude/projects/` contains `<command-name>/design</command-name>` and `"entrypoint":"cli"`.
8. Exit cleanly: send `"/exit"` then `"\r"` and poll until the process exits. Never leave a background Claude Session running.
9. Whatever the provider returns, `DESIGN.md` must still carry every required output above; fill the gaps yourself before rendering.

## `.design-brief.md` Handoff Template (`claude-design` only)

The pure-Hermes provider reads the Card directly and writes no brief.

```markdown
# Design Brief: <feature>

Do not commit this file or any file under <design_dir>. Do not edit repository files.

## Request and target surfaces
- <what changes, on which screen / surface, and where it lives in the Repository>

## Real data shapes
- <entity: fields, typical lengths, empty / large cases, taken from the Repository or spec.md>

## Platform and owner constraints
- <build step, SDK surface, theme variables, light/dark, viewport widths, explicit owner measurements>

## Repository design system (cite paths, do not copy raw values)
- Tokens: <path>; shared components: <paths>; nearby screen to match: <path>

## Required outputs
- DESIGN.md covering the user path, changed interactions, meaningful states, responsive and accessibility
  behavior, design system fit, owner constraints, Acceptance Criteria -> Behavior Map and Non-Goals.
- Self-contained static HTML previews (no CDN, assets or build step) rendering every meaningful state.

## Files not to touch
- <paths>
```

## Binding `DESIGN.md` Template

Keep only the sections the change touches; each line should be something Build would otherwise have to guess.

```markdown
# <Feature> Design

## User Path
- <PLACE (entry)> → <what's shown> → [<Action>] → <where it leads / what changes>
(Or: "Flow unchanged" with one line on why.)

## Changed Interactions
- <control>: <what it does, where it leads, confirmation if destructive>

## Meaningful States
- <state>: <what the user sees>; rendered in <preview / screenshot>

## Responsive and Accessibility
- Desktop → narrow: <what reflows, stacks, truncates or hides>
- Keyboard / focus order, accessible names, contrast per theme

## Design System Fit
- Reused: <component / token path>; extended: <path, why>; new: <why nothing existing fits>

## Owner Constraints and Measurements
- <constraint>: <value>; met by <how>

## Acceptance Criteria -> Behavior Map
| Acceptance criterion | Observable behavior | How to check (Build / Code Check / Behavior Check) |
| --- | --- | --- |

## Previews and Screenshots
- <preview.html>, <preview-desktop.png>, <preview-narrow.png>; frozen `visual_diff` baselines if any.

## Non-Goals
- <explicitly out of scope>
```

## Rendered Verification

A state or viewport counts as checked only when you saw it rendered with `vision_analyze`; a neighbouring state, the code, or a description does not count. In `self_audit`, list what you checked and each meaningful state or viewport you did not, with the reason. When a render shows a defect, fix the preview, then re-render and re-inspect the renders that change could affect; unaffected renders keep their evidence.

## `kanban_complete` Metadata Schema

```json
{
  "phase": "design",
  "provider_used": "hermes",
  "design_dir": "<absolute path to design/>",
  "design_doc": "<absolute path to design/DESIGN.md>",
  "artifact_url": null,
  "preview_files": ["<absolute path to design/preview.html>"],
  "screenshots": [
    "<absolute path to design/preview-desktop.png>",
    "<absolute path to design/preview-narrow.png>"
  ],
  "self_audit": {
    "viewports": ["desktop", "narrow"],
    "states_checked": ["default", "empty", "error"],
    "states_not_checked": []
  },
  "open_shaping_decisions": [],
  "approval_policy": "ask"
}
```

`provider_used` is `hermes` or `claude-design`; `artifact_url` is the `claude.ai/artifact/<id>` link when `claude-design` ran, else `null`.

## Optional Craft Heuristics

Defaults worth considering where the Repository is silent; none is a required output, and the Repository's design rules always win.

- **Action emphasis:** at most one primary action per screen or open dialog; supporting actions share emphasis.
- **Click destinations:** new place → page; inspect an item → detail or side panel; short task ending in Save/Create → dialog; pick one option → menu that applies immediately; expand/toggle → inline. Confirm only destructive or irreversible actions, naming the consequence.
- **One home per entity:** details and main actions live together; other surfaces summarize and link there.
- **Saving model:** whole form → one Save; independent sections → save per section; instant toggles → save on change.
- **Layout stability:** hover and state changes never shift neighbours; gaps between groups exceed gaps within a group.
- **Restraint:** no decorative badges, unrequested counters, redundant dividers or boxes, placeholder text or repeated fixture names.

## Error Handling (Long Form)

- **Claude CLI missing or unauthenticated (`claude-design`):** never substitute fake artifacts. Block with `needs_input` naming the missing prerequisite, or recommend switching `design_provider` to `hermes`.
- **Interactive Session stalls (>15 minutes, no log progress):** send one lone `"\r"` to flush an unsubmitted prompt; if still idle, exit cleanly, Retry once, and escalate via `needs_input` if it stalls again.
- **Material ambiguity the Repository + `spec.md` cannot resolve:** block with `needs_input` carrying one focused question and a recommended option. Do not design both branches silently.
- **Repository design system conflicts with a heuristic:** the Repository wins.
- **No Repository design system at all:** keep tokens as named CSS variables in the preview and record them in `DESIGN.md` so Build can introduce them deliberately.
- **Rendered defect:** fix and re-render the affected previews; never hand off unverified mockups.
- **Repository left dirty:** design artifacts live only under `<design_dir>`; restore any accidental Repository edits before completing.

## Worked Example A: Small Change, Flow Unchanged

```text
Card: [design] Tighten row spacing in the settings list (provider: hermes, approval: ask)

DESIGN.md (whole file, about a dozen lines):
  User Path: Flow unchanged; only vertical rhythm changes.
  Design System Fit: rows use the existing spacing token (cited path) instead of a raw value.
  Responsive and Accessibility: rows keep the same reflow at narrow width; hit targets stay
  at the Repository's minimum size; no contrast change.
  Owner Constraints: owner asked for 8 rows visible at 800px height; met at 8.
  Acceptance Criteria -> Behavior Map: one row; Non-Goals: no copy or ordering change.
Preview: preview.html with realistic settings rows in light and dark.
Verify: desktop + narrow renders inspected; checked: default rows in both themes;
  not checked: none (no new states).
Complete: design_doc, preview_files, two screenshots, self_audit.
```

## Worked Example B: Complex Interactive Change

```text
Card: [design] Add archive to the project list (provider: claude-design, approval: ask)

Prerequisite: `claude` on PATH and signed in; otherwise block needs_input or recommend hermes.
Material question: does archive need a confirmation? spec.md says archive is reversible, so
  no confirmation; an Undo notice instead. (Had spec.md been silent on reversibility: block
  needs_input with that one question and a recommendation.)
Handoff: .design-brief.md with request, data shapes, token/component paths, required outputs.
DESIGN.md:
  User Path: Projects list → [Archive] in row menu → row leaves the list, notice offers
  [Undo] → Archived filter shows it.
  Changed Interactions: row menu gains Archive; notice gains Undo; filter gains Archived.
  Meaningful States: menu open, archiving, archived notice, empty Archived filter, archive failed.
  Responsive and Accessibility: at narrow width the notice spans the viewport above the last
  row; menu reachable by keyboard; notice announced to screen readers.
  Design System Fit: row and notice reused; menu extended by one item; filter composed from
  the shared segmented control.
Verify: desktop + narrow renders of each state; the notice overlapped the last row at narrow
  width → fixed, re-rendered the narrow notice and archived states only.
Complete: provider_used claude-design, artifact_url, design_doc, previews, screenshots, self_audit.
```
