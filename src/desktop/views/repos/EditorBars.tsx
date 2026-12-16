// The save and discard bars shared by a repository card's two editors (`Edit policy`, `Specialist reviewers`) and
// their one close path: Escape, Cancel and the card's own buttons all ask before a draft is dropped.
import type { KeyboardEvent } from 'react'
import { useEffect, useState } from '../../api/runtime'
import { plural } from '../../pure/formatters'

/** Close an editor; `then` runs after it closed (the card opening its other editor). */
export type CloseRequest = (then?: () => void) => void

export function GuardBar({ count, onKeep, onDiscard }: { count: number; onKeep: () => void; onDiscard: () => void }) {
  return <div className="fc2-savebar" role="alertdialog" aria-label="Discard changes?" data-guard="true">
    <span key="t" className="fc2-savebar-t">{`Discard ${plural(count, 'unsaved change', 'unsaved changes')}?`}</span>
    <button key="k" type="button" className="fc2-btn fc2-btn--sm" data-action="keep-editing" onClick={onKeep}>{'Keep editing'}</button>
    <button key="d" type="button" className="fc2-btn fc2-btn--sm" data-action="discard" onClick={onDiscard}>{'Discard'}</button>
  </div>
}

interface SaveBarProps { count: number; saving: boolean; held?: boolean; onClose: () => void; label: string; action: string }

/** The unsaved count, Cancel (Close without a draft) and the one filled submit button (off while `held`). */
export function SaveBar({ count, saving, held = false, onClose, label, action }: SaveBarProps) {
  return <div className="fc2-savebar">
    <span key="t" className="fc2-savebar-t" aria-live="polite">{count > 0 ? plural(count, 'unsaved change', 'unsaved changes') : 'No changes yet'}</span>
    <button key="c" type="button" className="fc2-btn fc2-btn--sm" data-action="close-editor" disabled={saving} onClick={onClose}>{count > 0 ? 'Cancel' : 'Close'}</button>
    <button key="s" type="submit" className="fc2-btn fc2-btn--sm fc2-btn--pri" data-action={action} disabled={saving || held || count === 0} aria-busy={saving ? 'true' : 'false'}>
      {saving ? 'Saving…' : label}
    </button>
  </div>
}

/** A form keydown handler that consumes Escape (default and propagation) and runs `close`. */
export function closeOnEscape(close: () => void): (e: KeyboardEvent<HTMLFormElement>) => void {
  return (e: KeyboardEvent<HTMLFormElement>) => {
    if (e.key !== 'Escape') return
    e.preventDefault()
    e.stopPropagation()
    close()
  }
}

/**
 * An editor's close: nothing while saving, at once without a draft, else the discard question first. `discard` closes
 * and then runs the continuation the request carried.
 */
export function useGuardedClose(count: number, saving: boolean, onClose: () => void) {
  const [ask, setAsk] = useState<{ then?: (() => void) | undefined } | null>(null)
  const close: CloseRequest = then => {
    if (saving) return
    if (count > 0) { setAsk({ then }); return }
    onClose()
    then?.()
  }
  const discard = () => {
    const then = ask?.then
    setAsk(null)
    onClose()
    then?.()
  }
  return { guard: ask !== null && count > 0, close, keep: () => setAsk(null), discard }
}

/** Hand an open editor's latest close to its card (`closeRef`) after each render; unmounting takes it back. */
export function useCloseFor(closeRef: { current: CloseRequest | null } | undefined, close: CloseRequest): void {
  useEffect(() => {
    if (closeRef === undefined) return undefined
    closeRef.current = close
    return () => { closeRef.current = null }
  })
}
