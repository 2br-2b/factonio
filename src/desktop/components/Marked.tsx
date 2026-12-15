// Served text with every invisible character made visible: the one marker renderer of every served string a card or
// action shows.
import type { ReactNode } from 'react'

// Every character that does not show as itself: controls, format characters (bidi marks, embeddings, overrides and
// isolates, soft hyphen, joiners, tags), line / paragraph separators and the other default-ignorable code points
// (fillers, variation selectors). Any of them could make a name look like another, so each one shows as a marker.
const HIDDEN_CHARS = /([\p{Cc}\p{Cf}\p{Zl}\p{Zp}\p{Default_Ignorable_Code_Point}])/u

const codePoint = (ch: string) => `U+${(ch.codePointAt(0) ?? 0).toString(16).toUpperCase().padStart(4, '0')}`

/** A line break or tab inside multi-line prose: shown as itself, never as a marker. */
const LAYOUT = new Set(['\n', '\t'])

/**
 * Served text with every control, bidi, format or other invisible character as a visible `U+XXXX` marker (`lines`:
 * multi-line prose, whose line breaks and tabs stay as they are). Text without one stays a plain string.
 */
export function marked(text: string, lines = false): string | ReactNode[] {
  const parts = text.split(HIDDEN_CHARS)
  const shown = (p: string, i: number) => i % 2 === 0 || (lines && LAYOUT.has(p))
  if (parts.every(shown)) return text
  return parts.map((p, i) => (shown(p, i)
    ? p
    : <span key={i} className="fc2-iv-mark" data-mark={codePoint(p)} title={codePoint(p)}>{codePoint(p)}</span>))
}
