import type { PluginContext } from '@hermes/plugin-sdk'
import type { ChangeEvent, FormEvent } from 'react'
import { usePendingLocks } from '../../api/locks'
import { host, useQueryClient, useState } from '../../api/runtime'
import { parseV2Error, putResources, v2Key } from '../../api/v2'
import { Glyph } from '../../components/Glyph'
import type { ResourcesPolicyV2 } from '../../types/api.generated'
import { Section } from './policyFields'

/** One resource in the draft; `undo` holds the slot names from before the last Autofill until the next slot edit. */
interface Row {
  readonly name: string
  readonly slots: readonly string[]
  readonly undo: readonly string[] | null
}

const LOCK = 'host'

/**
 * The slot names after "Autofill": the first slot's whole number, then one more for each later slot
 * (`['1000', '', 'x']` -> `['1000', '1001', '1002']`). Null when there is nothing to fill: fewer than two slots,
 * or a first slot that is not a whole number. BigInt keeps very large numbers exact.
 */
function autofillSlots(slots: readonly string[]): string[] | null {
  const first = (slots[0] ?? '').trim()
  if (slots.length < 2 || !/^\d+$/.test(first)) return null
  const start = BigInt(first)
  return slots.map((_, i) => String(start + BigInt(i)))
}

const draftOf = (resources: ResourcesPolicyV2): Row[] => resources.items.map(r => ({ name: r.name, slots: r.slots, undo: null }))

/** The first name two rows share (a JSON object can hold it only once), else null. */
function duplicateName(rows: readonly Row[]): string | null {
  const seen = new Set<string>()
  for (const r of rows) {
    if (seen.has(r.name)) return r.name
    seen.add(r.name)
  }
  return null
}

function ResourcesTable({ resources }: { resources: ResourcesPolicyV2 }) {
  if (resources.items.length === 0) return <p className="fc2-help">{'No shared resources are configured.'}</p>
  return <table className="fc2-tbl">
    <thead key="h"><tr><th key="n" scope="col">{'Resource'}</th><th key="s" scope="col">{'Slots'}</th><th key="u" scope="col">{'In use'}</th><th key="q" scope="col">{'Queued'}</th></tr></thead>
    <tbody key="b">
      {resources.items.map(r => <tr key={r.name} data-resource={r.name}>
        <th key="n" scope="row"><code className="fc2-mono">{r.name}</code></th>
        <td key="s">{r.slots.map(s => <code key={s} className="fc2-mono">{`${s} `}</code>)}</td>
        <td key="u">{String(r.in_use)}</td>
        <td key="q">{String(r.queued)}</td>
      </tr>)}
    </tbody>
  </table>
}

function RowEditor({ row, index, onChange, onRemove }: { row: Row; index: number; onChange: (next: Row) => void; onRemove: () => void }) {
  const filled = autofillSlots(row.slots)
  const setSlots = (slots: readonly string[]) => onChange({ ...row, slots, undo: null })
  const undo = row.undo
  return <fieldset className="fc2-field" data-resource-row={String(index)}>
    <label key="l" className="fc2-label" htmlFor={`fc2-res-name-${index}`}>{'Resource name'}</label>
    <input key="n" id={`fc2-res-name-${index}`} name={`name-${index}`} className="fc2-in fc2-mono" type="text" spellCheck={false} autoComplete="off" value={row.name}
      onChange={(e: ChangeEvent<HTMLInputElement>) => onChange({ ...row, name: String(e.target.value) })} />
    <span key="sl" className="fc2-label">{'Slot names'}</span>
    {row.slots.map((slot, j) => <div key={`s${j}`} className="fc2-field fc2-field--inline">
      <input key="i" name={`slot-${index}-${j}`} aria-label={`Slot ${j + 1}`} className="fc2-in fc2-mono" type="text" spellCheck={false} autoComplete="off" value={slot}
        onChange={(e: ChangeEvent<HTMLInputElement>) => setSlots(row.slots.map((s, k) => (k === j ? String(e.target.value) : s)))} />
      {row.slots.length > 1
        ? <button key="x" type="button" className="fc2-btn fc2-btn--sm" data-action="remove-slot" aria-label={`Remove slot ${j + 1}`} onClick={() => setSlots(row.slots.filter((_, k) => k !== j))}><Glyph kind="x" /></button>
        : null}
    </div>)}
    <div key="a" className="fc2-field fc2-field--inline">
      <button key="add" type="button" className="fc2-btn fc2-btn--sm" data-action="add-slot" onClick={() => setSlots([...row.slots, ''])}>{'Add slot'}</button>
      {filled === null ? null
        : <button key="fill" type="button" className="fc2-btn fc2-btn--sm" data-action="autofill-slots" title={`Number the slots ${filled[0]}, ${filled[1]}, …`}
            onClick={() => onChange({ ...row, slots: filled, undo: row.slots })}>{'Autofill'}</button>}
      {undo === null ? null
        : <button key="undo" type="button" className="fc2-btn fc2-btn--sm" data-action="undo-autofill" onClick={() => onChange({ ...row, slots: undo, undo: null })}>{'Undo autofill'}</button>}
      <button key="rm" type="button" className="fc2-btn fc2-btn--sm" data-action="remove-resource" onClick={onRemove}>{'Remove resource'}</button>
    </div>
  </fieldset>
}

function DraftForm({ draft, setDraft, error, saving, onSubmit, onCancel }: {
  draft: readonly Row[]; setDraft: (rows: Row[]) => void; error: string | null; saving: boolean
  onSubmit: (e: FormEvent<HTMLFormElement>) => void; onCancel: () => void
}) {
  return <form className="fc2-editor" data-resources-editor="true" aria-label="Edit shared resources" aria-busy={saving ? 'true' : 'false'} noValidate onSubmit={onSubmit}>
    <div key="rows" className="fc2-form-grid">
      {draft.map((row, i) => <RowEditor key={`r${i}`} row={row} index={i}
        onChange={next => setDraft(draft.map((r, k) => (k === i ? next : r)))}
        onRemove={() => setDraft(draft.filter((_, k) => k !== i))} />)}
    </div>
    {error === null ? null : <p key="e" className="fc2-err" role="alert">{error}</p>}
    <div key="bar" className="fc2-savebar">
      <button key="add" type="button" className="fc2-btn fc2-btn--sm" data-action="add-resource" onClick={() => setDraft([...draft, { name: '', slots: [''], undo: null }])}>{'Add resource'}</button>
      <button key="c" type="button" className="fc2-btn fc2-btn--sm" data-action="cancel-resources" disabled={saving} onClick={onCancel}>{'Cancel'}</button>
      <button key="s" type="submit" className="fc2-btn fc2-btn--sm fc2-btn--pri" data-action="save-resources" disabled={saving} aria-busy={saving ? 'true' : 'false'}>{saving ? 'Saving…' : 'Save resources'}</button>
    </div>
  </form>
}

/**
 * "Shared resources": the owner's host-wide slots (`settings.resources`) with live use, and an editor that PUTs the
 * whole set; the server validates and stores it. Absent on an older backend that omits ``resources``.
 */
export function ResourcesSection({ ctx, resources }: { ctx: PluginContext; resources: ResourcesPolicyV2 | undefined }) {
  const client = useQueryClient()
  const [draft, setDraft] = useState<Row[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const locks = usePendingLocks(ctx, 'resources')
  const saving = locks.has(LOCK)
  if (resources === undefined) return null
  const close = () => { setDraft(null); setError(null) }
  const save = async (e: FormEvent<HTMLFormElement>, rows: readonly Row[]) => {
    e.preventDefault()
    const duplicate = duplicateName(rows)
    if (duplicate !== null) {
      setError(`Two resources are named ${duplicate}.`)
      return
    }
    if (!locks.claim(LOCK)) return
    setError(null)
    try {
      await putResources(ctx, Object.fromEntries(rows.map(r => [r.name, r.slots])))
    } catch (err) {
      setError(parseV2Error(err).message)
      return
    } finally {
      locks.release(LOCK)
    }
    client.invalidateQueries({ queryKey: v2Key('policy') }).catch(() => undefined)
    host.notify({ kind: 'success', message: 'Saved shared resources' })
    close()
  }
  const aside = draft === null
    ? <button key="e" type="button" className="fc2-btn fc2-btn--sm" data-action="edit-resources" onClick={() => setDraft(draftOf(resources))}>{'Edit'}</button>
    : null
  const body = draft === null
    ? <ResourcesTable key="t" resources={resources} />
    : <DraftForm key="f" draft={draft} setDraft={setDraft} error={error} saving={saving} onSubmit={e => { void save(e, draft) }} onCancel={close} />
  return <Section id="fc2-pr-h" title="Shared resources" aside={aside}>
    {resources.error === null ? null : <p key="w" className="fc2-note" data-tone="warn"><Glyph kind="dia" />{` ${resources.error}`}</p>}
    {body}
    <p key="n" className="fc2-help">{'Hooks that claim a resource take turns for its slots across every Workstream on this host. Owner-only.'}</p>
  </Section>
}
