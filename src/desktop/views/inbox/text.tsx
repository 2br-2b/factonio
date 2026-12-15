// Small presentation pieces of inbox items and the intervention card: a served time as an age, a state glyph in its
// tone, and a served file name with every invisible character made visible.
import { marked } from '../../components/Marked'
import { Glyph } from '../../components/Glyph'
import type { GlyphKind } from '../../components/Glyph'
import { fmtAgo } from '../../pure/formatters'

/** A served `created_ms` as an age (`5m ago`); none when unknown. */
export const createdAgo = (ms: number | null | undefined): string | null => (ms == null ? null : fmtAgo(new Date(ms).toISOString()))

/** One state glyph in its tone (`warn`, `ok`, `muted`); decorative unless `label` names it. */
export const Tone = ({ tone, kind, label }: { tone: string; kind: GlyphKind; label?: string }) =>
  <span className="fc2-tone" data-tone={tone}><Glyph kind={kind} label={label} /></span>

/**
 * A served file name (already escaped by the server) as text: monospace, spaces kept, wrapping anywhere, isolated from
 * the text around it; every control, bidi, format or other invisible character renders as a visible `U+XXXX` marker.
 */
export function FileName({ name }: { name: string }) {
  return <code className="fc2-mono fc2-iv-file" data-part="file">{marked(name)}</code>
}
