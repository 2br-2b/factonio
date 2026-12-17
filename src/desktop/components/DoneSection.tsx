import type { ReactNode } from 'react'
import { Disclosure } from './Disclosure'

/** Served unit `activity` codes grouped under `Done · N`: exactly these; a missing or unfamiliar code stays above. */
const DONE_ACTIVITIES: ReadonlySet<unknown> = new Set(['merged', 'closed'])

export const isDone = (u: { activity?: unknown }): boolean => DONE_ACTIVITIES.has(u.activity)

/** Served units in served order: the rest above, then the done ones (no ranking; each unit once). */
export function splitDone<T extends { activity?: unknown }>(units: readonly T[]) {
  return { rest: units.filter(u => !isDone(u)), done: units.filter(isDone) }
}

/** The Done group's default signature: `none` (no control), `mixed` (collapsed) or `all` (expanded). */
export type DoneMix = 'none' | 'mixed' | 'all'

export const doneMix = (units: readonly { activity?: unknown }[]): DoneMix => {
  const { rest, done } = splitDone(units)
  return done.length === 0 ? 'none' : rest.length === 0 ? 'all' : 'mixed'
}

interface DoneSectionProps {
  /** The controlled region's DOM id: unique per surface and workstream. */
  id: string
  count: number
  defaultOpen?: boolean
  open?: boolean
  onToggle?: () => void
  children: ReactNode
}

/** The trailing `Done · N` disclosure over a list's done unit rows (rendered only while open). */
export function DoneSection({ count, children, ...disclosure }: DoneSectionProps) {
  return <div className="fc2-done" data-section="done">
    <Disclosure {...disclosure} summary={<span className="fc2-done-label">{`Done \u00b7 ${count}`}</span>}>{children}</Disclosure>
  </div>
}
