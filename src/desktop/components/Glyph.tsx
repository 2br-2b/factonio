import type { ReactNode } from 'react'
import { useMemo } from '../api/runtime'

// State glyphs differ by SHAPE so state survives forced colours: ring, spinner, dot, cross, diamond, half, dash,
// pause.
export type GlyphKind = 'ring' | 'spin' | 'dot' | 'x' | 'dia' | 'half' | 'dash' | 'pause'

const SHAPES: Readonly<Record<Exclude<GlyphKind, 'spin'>, ReactNode>> = {
  ring: <circle className="fc2-g-s" cx={5.5} cy={5.5} r={3.6} />,
  dot: <circle cx={5.5} cy={5.5} r={4.2} />,
  x: <path className="fc2-g-s" d="M2.2 2.2l6.6 6.6M8.8 2.2 2.2 8.8" />,
  dia: <path d="M5.5.6 10.4 5.5 5.5 10.4.6 5.5Z" />,
  half: [<circle key="c" className="fc2-g-s" cx={5.5} cy={5.5} r={3.6} />, <path key="p" d="M5.5 1.9a3.6 3.6 0 0 1 0 7.2Z" />],
  dash: <path className="fc2-g-s" d="M2.5 5.5h6" />,
  /** A paused workstream (served `paused`): two bars. */
  pause: <path d="M2.3 1.5h2.3v8H2.3zM6.4 1.5h2.3v8H6.4z" />,
}

/** The `.fc2-spin` rotation period in styles.ts (1.2s); the phase lock must use the same value. */
const SPIN_PERIOD_MS = 1200

const a11y = (label: string | null | undefined) => ({ role: label ? 'img' : undefined, 'aria-label': label || undefined, 'aria-hidden': label ? undefined : 'true' as const })

/** The phase sampled for the current synchronous render pass; cleared on the next microtask. */
let passPhase: string | null = null

/** One clock sample per render pass, so spinners mounted together never straddle a millisecond or a period wrap. */
function spinPhase(): string {
  if (passPhase === null) {
    passPhase = `-${Math.floor((globalThis.performance?.now?.() ?? 0) % SPIN_PERIOD_MS)}ms`
    queueMicrotask(() => { passPhase = null })
  }
  return passPhase
}

/**
 * Pin each spin animation's start to the latest time at or before now where it shows the timeline's own phase (net
 * of its delay), so it rotates at once, in phase, however late it (re)started after render; a start in the future
 * would hold it still until then. Without Web Animations the render-time negative delay is the fallback lock.
 */
function lockPhase(el: Element | null): void {
  for (const anim of el?.getAnimations?.() ?? []) {
    const now = anim.timeline?.currentTime
    const delay = anim.effect?.getTiming().delay ?? 0
    if (typeof now === 'number') anim.startTime = now - ((((now + delay) % SPIN_PERIOD_MS) + SPIN_PERIOD_MS) % SPIN_PERIOD_MS)
  }
}

/**
 * The stock Hermes Desktop session spinner (ring + rounded quarter arc). Every spinner shows one shared rotation:
 * the negative delay, fixed at mount, is the fallback, and `lockPhase` re-pins the animation on mount and whenever
 * it (re)starts, so re-renders, late mounts and resumed animations never desync it. An image named `label`, else
 * "Running", so every running cue is announced; `null` only where visible text already names it.
 */
function Spinner({ label }: { label: string | null | undefined }) {
  const delay = useMemo(spinPhase, [])
  return <svg ref={lockPhase} onAnimationStart={e => { lockPhase(e.currentTarget) }} className="fc2-g fc2-spin" data-glyph="spinner" viewBox="0 0 10 10" focusable="false" style={{ animationDelay: delay }} {...a11y(label === null ? null : label || 'Running')}>
    <circle key="r" cx={5} cy={5} fill="none" r={4} stroke="currentColor" strokeOpacity={0.25} strokeWidth={1.6} />
    <path key="a" d="M5 1a4 4 0 0 1 4 4" fill="none" stroke="currentColor" strokeLinecap="round" strokeWidth={1.6} />
  </svg>
}

/** One 11px state glyph; decorative unless `label` names it (the spinner is named unless `label` is null). */
export function Glyph({ kind, label }: { kind: GlyphKind; label?: string | null | undefined }) {
  if (kind === 'spin') return <Spinner label={label} />
  return <svg className="fc2-g" data-glyph={kind} viewBox="0 0 11 11" focusable="false" {...a11y(label)}>
    {SHAPES[kind]}
  </svg>
}
