import type { FramingStepV2, UnitDetailV2, UnitSummaryV2 } from '../types/api.generated'
import { Glyph } from './Glyph'
import type { GlyphKind } from './Glyph'

type StageState = UnitSummaryV2['spine'][number]

const STATE_VIEW: Readonly<Record<StageState, { glyph: GlyphKind; tone: string; word: string }>> = {
  pending: { glyph: 'ring', tone: 'muted', word: 'waiting' },
  running: { glyph: 'spin', tone: 'info', word: 'running' },
  pass: { glyph: 'dot', tone: 'ok', word: 'passed' },
  fail: { glyph: 'x', tone: 'bad', word: 'rejected' },
  warn: { glyph: 'dia', tone: 'warn', word: 'needs attention' },
  skipped: { glyph: 'dash', tone: 'muted', word: 'skipped' },
}

/** The words of one served stage state (`pass` → `passed`); unknown states read as waiting. */
export const stageStateWord = (state: StageState): string => (STATE_VIEW[state] ?? STATE_VIEW.pending).word

/** The copy of a unit served without a Merge Gate: `Not started…` only while its served `merge_gate` stage is
 *  pending (or absent); a merged unit (an older gateway) reads as settled, any other stage by its state word. */
export const GATE_SETTLED = 'Merged. The Merge Gate settled when this change landed.'

export function gateIdle(unit: UnitDetailV2): string {
  if (unit.state === 'merged') return GATE_SETTLED
  const status = unit.stage_flow.find(s => s.stage === 'merge_gate')?.status ?? 'pending'
  return status === 'pending' ? 'Not started. CI, reviews and branch freshness are checked after AI Verification.' : `Merge Gate ${stageStateWord(status)}.`
}

type FramingStatus = FramingStepV2['status']
type View = Readonly<{ glyph: GlyphKind; tone: string; word: string }>

const FRAMING_VIEW: Readonly<Record<FramingStatus, View>> = {
  pending: { glyph: 'ring', tone: 'muted', word: 'queued' },
  running: { glyph: 'spin', tone: 'info', word: 'running' },
  pass: { glyph: 'dot', tone: 'ok', word: 'done' },
  awaiting: { glyph: 'half', tone: 'warn', word: 'awaiting your approval' },
  warn: { glyph: 'dia', tone: 'warn', word: 'needs attention' },
  fail: { glyph: 'x', tone: 'bad', word: 'blocked' },
  skipped: { glyph: 'dash', tone: 'muted', word: 'skipped' },
}

/** Glyph, tone and word of one served Define / Design step status; unknown statuses read as queued. */
export const framingStepView = (status: string): View => (Object.hasOwn(FRAMING_VIEW, status) ? FRAMING_VIEW[status as FramingStatus] : FRAMING_VIEW.pending)

const LEGACY_FRAMING: Readonly<Record<string, FramingStatus>> = { done: 'pass', queued: 'pending', attention: 'warn' }

/** An older gateway's served `framing` code (`done`, `queued`, `attention`, …) as a step status; none yet is queued. */
export const legacyFramingStatus = (code: string | null): string =>
  (code === null ? 'pending' : Object.hasOwn(LEGACY_FRAMING, code) ? LEGACY_FRAMING[code] ?? code : code)

/** One served Define / Design step status as its tone-coloured glyph, named `<label> <word>`. */
export function FramingGlyph({ status, label }: { status: string; label: string }) {
  const v = framingStepView(status)
  return <span className="fc2-spine-step" data-tone={v.tone} data-state={status}>
    <Glyph kind={v.glyph} label={`${label} ${v.word}`} />
  </span>
}

/** One served state as its tone-coloured shape glyph; decorative unless `label` names it. `still`: a running state
 * shows the non-spinning running mark (where another element already carries the item's one spinner). */
export function StateGlyph({ state, label, still = false }: { state: StageState; label?: string | undefined; still?: boolean }) {
  const v = STATE_VIEW[state] ?? STATE_VIEW.pending
  return <span className="fc2-spine-step" data-tone={v.tone} data-state={state}>
    <Glyph kind={still && v.glyph === 'spin' ? 'run' : v.glyph} label={label} />
  </span>
}

/**
 * The micro-spine: one glyph per served stage state, oldest first. `labels` are the served stage labels
 * (taxonomy `stages`); the whole spine is one image named "<label> <state>, …". `still`: see `StateGlyph`.
 */
export function Spine({ states, labels, still = false }: { states: readonly StageState[]; labels: readonly string[]; still?: boolean }) {
  const views = states.map(s => STATE_VIEW[s] ?? STATE_VIEW.pending)
  const name = views.map((v, i) => `${labels[i] ?? `Stage ${i + 1}`} ${v.word}`).join(', ')
  return <span className="fc2-spine" role="img" aria-label={name}>
    {states.map((s, i) => <StateGlyph key={String(i)} state={s} still={still} />)}
  </span>
}
