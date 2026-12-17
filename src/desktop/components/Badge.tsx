import type { ReactNode } from 'react'
import { Glyph } from './Glyph'
import type { GlyphKind } from './Glyph'

/** The five server-projected tones (`ok | bad | warn | info | muted`). */
export type Tone = 'ok' | 'bad' | 'warn' | 'info' | 'muted'

/** The shape of a served tone: ok dot, bad cross, warn diamond; the others carry no glyph. */
export const TONE_GLYPH: Readonly<Partial<Record<Tone, GlyphKind>>> = { ok: 'dot', bad: 'x', warn: 'dia' }

/** A served `paused: true` workstream status carries the two-bar glyph; anything else keeps its tone's. */
export const pausedGlyph = (paused: boolean | null | undefined): GlyphKind | undefined => (paused === true ? 'pause' : undefined)

/** The single pill primitive: `sm` (20px) or `md` (24px), tone from the server, a shape glyph for ok/bad/warn. The
 * glyph is decorative (a spinner too): the badge text names the state. */
export function Badge({ tone = 'muted', size = 'sm', glyph, children }: { tone?: Tone; size?: 'sm' | 'md'; glyph?: GlyphKind | null | undefined; children: ReactNode }) {
  const kind = glyph === undefined ? TONE_GLYPH[tone] : glyph
  return <span className={`fc2-badge fc2-badge--${size}`} data-tone={tone}>
    {kind ? <Glyph key="g" kind={kind} label={null} /> : null}
    {children}
  </span>
}
