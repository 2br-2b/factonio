import type { ReactNode } from 'react'
import { TONE_GLYPH } from './Badge'
import type { Tone } from './Badge'
import { Glyph } from './Glyph'

/** A served tone as its shape glyph; decorative unless `label` names it. */
export function ToneGlyph({ tone, label }: { tone: Tone; label?: string | undefined }) {
  return <span className="fc2-tone" data-tone={tone}><Glyph kind={TONE_GLYPH[tone] ?? 'ring'} label={label} /></span>
}

/** A served running item's info-toned spinner; decorative (visible text names the state). */
export const RunningGlyph = () => <span className="fc2-tone" data-tone="info"><Glyph kind="spin" label={null} /></span>

/** One served cell: its state glyph, label and served value (rail stage rows, Inspector Merge Gate); `tone` is the cell's served tone. */
export function Cell({ glyph, label, value, tone }: { glyph: ReactNode; label: string; value?: string | null; tone?: Tone | undefined }) {
  return <span className="fc2-cell" data-tone={tone}>
    {glyph}
    <span key="l">{label}</span>
    {value ? <span key="v" className="fc2-cell-v">{value}</span> : null}
  </span>
}
