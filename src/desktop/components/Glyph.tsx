import type { ReactNode } from 'react'
import { useMemo } from '../api/runtime'

// State glyphs differ by SHAPE so state survives forced colours: ring, spinner, dot, cross, diamond, half, dash.
export type GlyphKind = 'ring' | 'spin' | 'dot' | 'x' | 'dia' | 'half' | 'dash' | 'plus'

const SHAPES: Readonly<Record<Exclude<GlyphKind, 'spin'>, ReactNode>> = {
  ring: <circle className="fc2-g-s" cx={5.5} cy={5.5} r={3.6} />,
  dot: <circle cx={5.5} cy={5.5} r={4.2} />,
  x: <path className="fc2-g-s" d="M2.2 2.2l6.6 6.6M8.8 2.2 2.2 8.8" />,
  dia: <path d="M5.5.6 10.4 5.5 5.5 10.4.6 5.5Z" />,
  half: [<circle key="c" className="fc2-g-s" cx={5.5} cy={5.5} r={3.6} />, <path key="p" d="M5.5 1.9a3.6 3.6 0 0 1 0 7.2Z" />],
  dash: <path className="fc2-g-s" d="M2.5 5.5h6" />,
  plus: <path className="fc2-g-s" d="M5.5 2.5v6M2.5 5.5h6" />,
}

/** The `.fc2-spin` rotation period in styles.ts (1.2s); the phase lock must use the same value. */
const SPIN_PERIOD_MS = 1200

const a11y = (label: string | null | undefined) => ({ role: label ? 'img' : undefined, 'aria-label': label || undefined, 'aria-hidden': label ? undefined : 'true' as const })

/**
 * The stock Hermes Desktop session spinner (ring + rounded quarter arc). The negative delay, fixed at mount, puts
 * every spinner on one shared rotation, so re-renders and late mounts never restart or desync it. An image named
 * `label`, else "Running", so every running cue is announced; `null` only where visible text already names it.
 */
function Spinner({ label }: { label: string | null | undefined }) {
  const delay = useMemo(() => `-${Math.floor((globalThis.performance?.now?.() ?? 0) % SPIN_PERIOD_MS)}ms`, [])
  return <svg className="fc2-g fc2-spin" data-glyph="spinner" viewBox="0 0 10 10" focusable="false" style={{ animationDelay: delay }} {...a11y(label === null ? null : label || 'Running')}>
    <circle key="r" cx={5} cy={5} fill="none" r={4} stroke="currentColor" strokeOpacity={0.25} strokeWidth={1.6} />
    <path key="a" d="M5 1a4 4 0 0 1 4 4" fill="none" stroke="currentColor" strokeLinecap="round" strokeWidth={1.6} />
  </svg>
}

/** The git-merge icon (not a state shape, so not a `GlyphKind`): an image named and titled `Merged`. */
export function MergeIcon() {
  return <span className="fc2-merge" title="Merged">
    <svg className="fc2-g" data-glyph="merge" viewBox="0 0 11 11" focusable="false" role="img" aria-label="Merged">
      <circle key="a" className="fc2-g-s" cx={3} cy={2.2} r={1.3} />
      <circle key="b" className="fc2-g-s" cx={3} cy={8.8} r={1.3} />
      <circle key="c" className="fc2-g-s" cx={8.6} cy={6.2} r={1.3} />
      <path key="p" className="fc2-g-s" d="M3 3.5v4M3 3.5c0 1.7 1.7 2.7 4.3 2.7" />
    </svg>
  </span>
}

/** One 11px state glyph; decorative unless `label` names it (the spinner is named unless `label` is null). The spinner is the only running cue. */
export function Glyph({ kind, label }: { kind: GlyphKind; label?: string | null | undefined }) {
  if (kind === 'spin') return <Spinner label={label} />
  return <svg className="fc2-g" data-glyph={kind} viewBox="0 0 11 11" focusable="false" {...a11y(label)}>
    {SHAPES[kind]}
  </svg>
}
