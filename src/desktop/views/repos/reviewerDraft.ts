// The Specialist reviewers drawer's draft: the owner's unsaved adds, edits and removals over the served policy, and the
// full list one save sends. Nothing here validates a reviewer beyond "this field is empty", computes a digest or
// predicts a revision: `PATCH /repos/{slug}` is the one validator, and the saved revisions are read back as served.
import type { SpecialistPolicyReviewerV2 } from '../../types/api.generated'

export type ReviewerField = 'id' | 'name' | 'role' | 'selection' | 'provider' | 'model' | 'effort' | 'brief'

/** One reviewer as the form edits it: every value a string, `''` for an unset optional one. */
export type ReviewerFields = Readonly<Record<ReviewerField, string>>

export type FieldErrors = Partial<Record<ReviewerField, string>>

/** A reviewer as `PATCH /repos/{slug}` takes it (`model: null` inherits the Code Check model). */
export interface ReviewerBody {
  readonly id: string
  readonly name: string
  readonly role: string
  readonly brief: string
  readonly model: { readonly provider: string | null; readonly model: string; readonly reasoning_effort: string | null } | null
}

/** The served policy a draft was started from: its edits are diffs against these reviewers, saved under this digest. */
export interface Base {
  readonly digest: string | null
  readonly reviewers: readonly SpecialistPolicyReviewerV2[]
  /** A save under `digest` was refused with `409`: held until the owner resolves it, even before a refresh lands. */
  readonly refused?: boolean
}

export interface Draft {
  /** Stored reviewer id -> its edited fields (only while they differ from the base reviewer). */
  readonly edits: Readonly<Record<string, ReviewerFields>>
  readonly removed: readonly string[]
  readonly added: readonly { readonly key: string; readonly fields: ReviewerFields }[]
  /** Set by the first change and cleared when the draft empties; never moved by a refresh. */
  readonly base: Base | null
}

export type Mark = 'new' | 'changed' | 'removed' | null
/** How the served list moved under an edited or removed row since its draft's base. */
export type Remote = 'changed' | 'removed' | null

export interface Row {
  /** The stored id, or `new:<n>` for a reviewer this draft adds. */
  readonly key: string
  readonly stored: SpecialistPolicyReviewerV2 | null
  readonly fields: ReviewerFields
  readonly mark: Mark
  readonly remote: Remote
}

export const EMPTY_DRAFT: Draft = { edits: {}, removed: [], added: [], base: null }

export const NEW_REVIEWER: ReviewerFields = { id: '', name: '', role: 'advisory', selection: 'inherit', provider: '', model: '', effort: '', brief: '' }

export const fieldsOf = (r: SpecialistPolicyReviewerV2): ReviewerFields => ({
  id: r.id, name: r.name, role: r.role, brief: r.brief, selection: r.model.selection,
  provider: r.model.provider ?? '', model: r.model.model ?? '', effort: r.model.reasoning_effort ?? '',
})

/** The values as typed (never trimmed or coerced: the route refuses what it does not accept). */
export function bodyOf(f: ReviewerFields): ReviewerBody {
  const model = f.selection === 'chosen' ? { provider: f.provider === '' ? null : f.provider, model: f.model, reasoning_effort: f.effort === '' ? null : f.effort } : null
  return { id: f.id, name: f.name, role: f.role, brief: f.brief, model }
}

const sameBody = (a: ReviewerFields, b: ReviewerFields) => JSON.stringify(bodyOf(a)) === JSON.stringify(bodyOf(b))

const isEmpty = (d: Draft) => Object.keys(d.edits).length === 0 && d.removed.length === 0 && d.added.length === 0
const touched = (d: Draft, id: string) => Object.hasOwn(d.edits, id) || d.removed.includes(id)

/** `next` bound to its base: the one it already has, else `served` (its first change); an emptied draft has none. */
export const anchored = (next: Draft, served: Base): Draft =>
  (isEmpty(next) ? { ...next, base: null } : { ...next, base: next.base ?? { digest: served.digest, reviewers: served.reviewers } })

/** The served list moved under the draft (or a save of it was refused): saving waits for the owner's choice. */
export const inConflict = (draft: Draft, servedDigest: string | null): boolean =>
  draft.base !== null && (draft.base.refused === true || draft.base.digest !== servedDigest)

/** A touched row: the owner's version over its base reviewer, with how the served one moved since. */
function touchedRow(draft: Draft, base: SpecialistPolicyReviewerV2, served: SpecialistPolicyReviewerV2 | undefined): Row {
  const edit = Object.hasOwn(draft.edits, base.id) ? draft.edits[base.id] : undefined
  const remote: Remote = served === undefined ? 'removed' : sameBody(fieldsOf(served), fieldsOf(base)) ? null : 'changed'
  return { key: base.id, stored: base, fields: edit ?? fieldsOf(base), mark: draft.removed.includes(base.id) ? 'removed' : 'changed', remote }
}

/**
 * The served reviewers (stored order) with the draft's rows over them, then touched reviewers the served list no
 * longer has (kept, never hidden), then the added ones. A touched row is always shown against its base reviewer.
 */
export function draftRows(served: readonly SpecialistPolicyReviewerV2[], draft: Draft): Row[] {
  const base = draft.base?.reviewers ?? served
  const baseOf = (r: SpecialistPolicyReviewerV2) => base.find(b => b.id === r.id) ?? r
  const rows: Row[] = served.map(r => (touched(draft, r.id)
    ? touchedRow(draft, baseOf(r), r)
    : { key: r.id, stored: r, fields: fieldsOf(r), mark: null, remote: null }))
  const gone = base.filter(b => touched(draft, b.id) && !served.some(r => r.id === b.id)).map(b => touchedRow(draft, b, undefined))
  return [...rows, ...gone, ...draft.added.map(a => ({ key: a.key, stored: null, fields: a.fields, mark: 'new' as const, remote: null }))]
}

const MODEL_FIELDS: readonly ReviewerField[] = ['selection', 'provider', 'model', 'effort']
const GROUPS: readonly (readonly ReviewerField[])[] = [['name'], ['role'], ['brief'], MODEL_FIELDS]

/** The owner's changed fields (the model as one group) over `served`; the rest is the served reviewer's. */
function overServed(edit: ReviewerFields, base: ReviewerFields, served: ReviewerFields): ReviewerFields {
  const out: Record<ReviewerField, string> = { ...served }
  for (const group of GROUPS) if (group.some(f => edit[f] !== base[f])) for (const f of group) out[f] = edit[f]
  return out
}

/**
 * The owner's explicit "Apply my changes to the current list": the draft rebased onto `served`. Only the fields the
 * owner changed move over; an edited reviewer the served list dropped comes back as a new one unless the owner also
 * removed it (a removal outranks the edit kept for Undo); removals of reviewers already gone are dropped. `nextKey`
 * names each re-added row.
 */
export function rebased(draft: Draft, served: Base, nextKey: () => string): Draft {
  const base = draft.base?.reviewers ?? []
  const edits: Record<string, ReviewerFields> = {}
  const back: { key: string; fields: ReviewerFields }[] = []
  for (const [id, edit] of Object.entries(draft.edits)) {
    const was = base.find(b => b.id === id)
    const now = served.reviewers.find(r => r.id === id)
    if (now === undefined) { if (!draft.removed.includes(id)) back.push({ key: nextKey(), fields: edit }); continue }
    const merged = was === undefined ? edit : overServed(edit, fieldsOf(was), fieldsOf(now))
    if (!sameBody(merged, fieldsOf(now))) edits[id] = merged
  }
  const removed = draft.removed.filter(id => served.reviewers.some(r => r.id === id))
  return anchored({ edits, removed, added: [...back, ...draft.added], base: { digest: served.digest, reviewers: served.reviewers } }, served)
}

export const changeCount = (rows: readonly Row[]): number => rows.filter(r => r.mark !== null).length

/** `row` now holds `fields`; a stored reviewer edited back to what is stored leaves the draft. */
export function withFields(draft: Draft, row: Row, fields: ReviewerFields): Draft {
  if (row.stored === null) return { ...draft, added: draft.added.map(a => (a.key === row.key ? { ...a, fields } : a)) }
  const edits = { ...draft.edits }
  if (sameBody(fields, fieldsOf(row.stored))) delete edits[row.key]
  else edits[row.key] = fields
  return { ...draft, edits }
}

/** Remove (or Undo removing) a stored reviewer; an added one simply leaves the draft. */
export function toggleRemoved(draft: Draft, row: Row): Draft {
  if (row.stored === null) return { ...draft, added: draft.added.filter(a => a.key !== row.key) }
  const removed = draft.removed.includes(row.key) ? draft.removed.filter(k => k !== row.key) : [...draft.removed, row.key]
  return { ...draft, removed }
}

const LABELS: Readonly<Partial<Record<ReviewerField, string>>> = { id: 'ID', name: 'Name', brief: 'Brief', model: 'Model name' }

/** "<Label> is required." for each empty field the form needs (a model name only for a chosen model). */
export function blankErrors(f: ReviewerFields): FieldErrors {
  const needed: ReviewerField[] = ['id', 'name', 'brief', ...(f.selection === 'chosen' ? ['model' as const] : [])]
  const errors: FieldErrors = {}
  for (const k of needed) if (f[k].trim() === '') errors[k] = `${LABELS[k] ?? k} is required.`
  return errors
}

/** The full list one save sends: every row but the removed ones, in the order shown. */
export const reviewersBody = (rows: readonly Row[]): ReviewerBody[] => rows.filter(r => r.mark !== 'removed').map(r => bodyOf(r.fields))

const VERB: Readonly<Record<Exclude<Mark, null>, string>> = { new: 'Add', changed: 'Edit', removed: 'Remove' }

/** One line per change for the save confirmation: adds, then edits, then removals. */
export function changeLines(rows: readonly Row[]): string[] {
  return (['new', 'changed', 'removed'] as const).flatMap(mark => rows.filter(r => r.mark === mark)
    .map(r => `${VERB[mark]} ${r.fields.name.trim() === '' ? r.fields.id : r.fields.name} · ${r.fields.role}`))
}

const SERVER_FIELD_RE = /specialist_reviewers\[(\d+)\]\.(id|name|role|brief|model)(?:\.(provider|model|reasoning_effort))?/
const MODEL_PART: Readonly<Record<string, ReviewerField>> = { provider: 'provider', model: 'model', reasoning_effort: 'effort' }

/** The row and field a `422` message names (`specialist_reviewers[<i>].<field>` of the list sent), else null. */
export function serverField(message: string, rows: readonly Row[]): { row: string; field: ReviewerField } | null {
  const m = SERVER_FIELD_RE.exec(message)
  const sent = rows.filter(r => r.mark !== 'removed')
  const row = m === null ? undefined : sent[Number(m[1])]
  if (m === null || row === undefined) return null
  const field = m[2] === 'model' ? MODEL_PART[m[3] ?? 'model'] ?? 'model' : m[2] as ReviewerField
  return { row: row.key, field: field === 'model' && row.fields.selection !== 'chosen' ? 'selection' : field }
}

/** What a reviewer row can ask of its drawer. `done` closes the open form, false while a required field is empty. */
export interface RowHandlers {
  readonly edit: (row: Row) => void
  readonly remove: (row: Row) => void
  readonly change: (row: Row, field: ReviewerField, value: string) => void
  readonly done: () => boolean
  readonly drop: (row: Row) => void
}
