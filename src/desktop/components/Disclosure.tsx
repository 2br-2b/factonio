import type { ReactNode } from 'react'
import { useState } from '../api/runtime'

export const CHEVRON = <svg className="fc2-chev" viewBox="0 0 16 16" aria-hidden="true" focusable="false"><path d="m6 3.5 4.5 4.5L6 12.5" /></svg>

interface DisclosureProps {
  id: string
  summary: ReactNode
  defaultOpen?: boolean
  /** Controlled: the owner keeps the open state (`onToggle` flips it), e.g. so it survives a remount. */
  open?: boolean
  onToggle?: () => void
  children: ReactNode
}

/** A button that shows or hides `children` (rendered only while open); `id` names the controlled region. */
export function Disclosure({ id, summary, defaultOpen = false, open: held, onToggle, children }: DisclosureProps) {
  const [own, setOwn] = useState(defaultOpen)
  const open = held ?? own
  const toggle = onToggle ?? (() => setOwn(o => !o))
  return <div className="fc2-disc" data-open={open ? 'true' : 'false'}>
    <button key="b" type="button" className="fc2-disc-btn" aria-expanded={open ? 'true' : 'false'} aria-controls={id} onClick={toggle}>
      {CHEVRON}
      {summary}
    </button>
    <div key="c" id={id} className="fc2-disc-body" hidden={!open}>{open ? children : null}</div>
  </div>
}
