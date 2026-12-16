// The reviewer rows of the Specialist reviewers drawer: name, ID, role, model and the brief (clamped to two lines
// while it can be edited, in full when read-only), the draft mark, and Edit / Remove / Undo; an open row shows its form.
import { useFocusWhen } from '../../api/host'
import { useState } from '../../api/runtime'
import { ReviewerForm } from './ReviewerForm'
import type { FieldErrors, ReviewerFields, Row, RowHandlers } from './reviewerDraft'

const EMPTY = 'No specialist reviewers yet. Code Check, Behavior Check and the Verification Panel run as usual.'
const MARK_TEXT: Readonly<Record<string, string>> = { new: ' · new', changed: ' · changed' }
const REMOTE_TEXT: Readonly<Record<string, string>> = { changed: ' · changed elsewhere', removed: ' · removed elsewhere' }

/** The model a row runs on: its chosen model as drafted, else the served Code Check model (`codeCheck`). */
function modelLine(row: Row, codeCheck: string | null): string {
  const f: ReviewerFields = row.fields
  if (f.selection === 'chosen') return [f.provider, f.model, f.effort === '' ? '' : `effort ${f.effort}`].filter(Boolean).join(' · ')
  return codeCheck ? `Code Check model · ${codeCheck}` : 'Code Check model'
}

const displayName = (row: Row) => (row.fields.name.trim() === '' ? 'New reviewer' : row.fields.name)

interface RowActsProps { row: Row; open: boolean; handlers: RowHandlers; focus: number | null; onEdit: () => void }

function RowActs({ row, open, handlers, focus, onEdit }: RowActsProps) {
  const edit = useFocusWhen<HTMLButtonElement>(focus)
  const name = displayName(row)
  if (row.mark === 'removed') {
    return <div className="fc2-rv-acts"><button type="button" className="fc2-btn fc2-btn--sm" data-action="undo-remove" aria-label={`Undo removing ${name}`} onClick={() => handlers.remove(row)}>{'Undo'}</button></div>
  }
  return <div className="fc2-rv-acts">
    <button key="e" ref={edit} type="button" className="fc2-btn fc2-btn--sm" data-action="edit-reviewer" aria-label={`Edit ${name}`} aria-expanded={open ? 'true' : 'false'} disabled={open} onClick={onEdit}>{'Edit'}</button>
    <button key="r" type="button" className="fc2-btn fc2-btn--sm" data-action="remove-reviewer" aria-label={`Remove ${name}`} onClick={() => handlers.remove(row)}>{'Remove'}</button>
  </div>
}

interface RowProps { slug: string; row: Row; editable: boolean; open: boolean; errors: FieldErrors; codeCheck: string | null; handlers: RowHandlers }

/** Name (with its draft mark), ID, role (or `Removed when you save`), model and the row's buttons. */
function RowHead({ row, editable, open, codeCheck, handlers, back }: RowProps & { back: number | null }) {
  const removed = row.mark === 'removed'
  const mark = row.mark === null ? undefined : MARK_TEXT[row.mark]
  const remote = row.remote === null ? undefined : REMOTE_TEXT[row.remote]
  return <div className="fc2-rv-head" data-remote={row.remote ?? undefined}>
    <span key="n" className="fc2-rv-name">{displayName(row)}{mark ? <span key="m" className="fc2-changed">{mark}</span> : null}{remote ? <span key="r" className="fc2-rv-remote">{remote}</span> : null}</span>
    {row.fields.id === '' ? null : <code key="id" className="fc2-mono">{row.fields.id}</code>}
    <span key="r" className="fc2-rv-role">{removed ? 'Removed when you save' : row.fields.role}</span>
    {removed ? null : <span key="m" className="fc2-help">{modelLine(row, codeCheck)}</span>}
    {editable ? <RowActs key="a" row={row} open={open} handlers={handlers} focus={back} onEdit={() => handlers.edit(row)} /> : null}
  </div>
}

function ReviewerRow(p: RowProps) {
  const { slug, row, editable, open, errors, codeCheck, handlers } = p
  // Closing the form hands focus back to this row's Edit button (`n` counts the closes).
  const [back, setBack] = useState<number | null>(null)
  const done = () => { if (handlers.done()) setBack(n => (n ?? 0) + 1) }
  return <li className="fc2-rv" data-reviewer={row.key} data-draft={row.mark ?? undefined} data-open={open ? 'true' : 'false'}>
    <RowHead key="h" {...p} back={back} />
    {open
      ? <ReviewerForm key="f" idBase={`fc2-rv-${slug}-${row.key}`.replace(/[^A-Za-z0-9_-]+/g, '-')} row={row} errors={errors} inheritLabel={codeCheck ? `Inherit (Code Check: ${codeCheck})` : 'Inherit (Code Check model)'}
          onChange={(field, value) => handlers.change(row, field, value)} onDone={done} onDrop={() => handlers.drop(row)} />
      : row.mark === 'removed' ? null : <p key="b" className="fc2-rv-brief" data-clamp={editable ? 'true' : undefined}>{row.fields.brief}</p>}
  </li>
}

export interface ListProps { slug: string; rows: readonly Row[]; editable: boolean; open: string | null; errors: FieldErrors; codeCheck: string | null; handlers: RowHandlers }

export function ReviewerList({ slug, rows, editable, open, errors, codeCheck, handlers }: ListProps) {
  if (rows.length === 0) return <p className="fc2-help" data-empty="reviewers">{EMPTY}</p>
  return <ul className="fc2-rv-list" aria-label="Reviewers">
    {rows.map(r => <ReviewerRow key={r.key} slug={slug} row={r} editable={editable} open={open === r.key} errors={open === r.key ? errors : {}} codeCheck={codeCheck} handlers={handlers} />)}
  </ul>
}
