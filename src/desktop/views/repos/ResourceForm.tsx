import type { ChangeEvent, FormEvent } from 'react'
import { Glyph } from '../../components/Glyph'
import { Seg } from '../../components/Seg'

export type Naming = 'numbered' | 'start' | 'custom'

/** The resource being created (`original` null) or edited; `undo` holds the custom names from before the last Autofill. */
export interface ResourceDraft {
  readonly original: string | null
  readonly name: string
  readonly count: number
  readonly naming: Naming
  readonly start: string
  readonly custom: readonly string[]
  readonly undo: readonly string[] | null
}

const WHOLE = /^\d+$/
const NAMINGS = [{ value: 'numbered', label: '0, 1, 2…' }, { value: 'start', label: 'Start at…' }, { value: 'custom', label: 'Custom names' }] as const

/** `n` slot names counting up from a whole number (BigInt keeps very large numbers exact). */
const countUp = (first: string, n: number): string[] => Array.from({ length: n }, (_, i) => String(BigInt(first) + BigInt(i)))

/** The slot names the draft saves; a blank name means the form is not finished. */
export function draftSlots(d: ResourceDraft): readonly string[] {
  if (d.naming === 'numbered') return countUp('0', d.count)
  if (d.naming === 'start') return WHOLE.test(d.start.trim()) ? countUp(d.start.trim(), d.count) : Array<string>(d.count).fill('')
  return d.custom
}

export const newDraft = (): ResourceDraft => ({ original: null, name: '', count: 1, naming: 'numbered', start: '', custom: [''], undo: null })

/** A saved resource reopens in the naming that reproduces its slots: 0, 1, 2…, a run counting up, else custom names. */
export function draftOf(name: string, slots: readonly string[]): ResourceDraft {
  const base = { original: name, name, count: slots.length, start: '', custom: slots, undo: null }
  const first = slots[0] ?? ''
  const run = WHOLE.test(first) ? countUp(first, slots.length) : []
  if (!slots.every((s, i) => s === run[i])) return { ...base, naming: 'custom' }
  return first === '0' ? { ...base, naming: 'numbered' } : { ...base, naming: 'start', start: first }
}

/** Custom names after Autofill: each blank slot gets the first slot's number plus its position; null when the first
 * slot is not a whole number or no later slot is blank. */
export function autofill(custom: readonly string[]): string[] | null {
  const first = (custom[0] ?? '').trim()
  if (!WHOLE.test(first) || !custom.slice(1).some(s => s.trim() === '')) return null
  const run = countUp(first, custom.length)
  return custom.map((s, i) => (s.trim() === '' ? run[i] ?? s : s))
}

function resize(d: ResourceDraft, count: number): ResourceDraft {
  const n = Math.max(1, count)
  return { ...d, count: n, custom: Array.from({ length: n }, (_, i) => d.custom[i] ?? ''), undo: null }
}

/** Switching to custom names starts from the slots the draft would save now, so nothing typed is lost. */
function setNaming(d: ResourceDraft, naming: Naming): ResourceDraft {
  const shown = draftSlots(d)
  const custom = naming === 'custom' && d.naming !== 'custom' && shown.every(s => s !== '') ? shown : d.custom
  return { ...d, naming, custom, undo: null }
}

const text = (e: ChangeEvent<HTMLInputElement>) => String(e.target.value)

function SlotCount({ d, onChange }: { d: ResourceDraft; onChange: (d: ResourceDraft) => void }) {
  return <span className="fc2-res-step" role="group" aria-label="Slots">
    <button key="d" type="button" className="fc2-btn fc2-btn--sm" data-action="fewer-slots" aria-label="Fewer slots" disabled={d.count <= 1} onClick={() => onChange(resize(d, d.count - 1))}>{'−'}</button>
    <input key="n" name="count" className="fc2-in fc2-mono" type="text" inputMode="numeric" aria-label="How many slots" value={String(d.count)}
      onChange={(e: ChangeEvent<HTMLInputElement>) => { const n = Number.parseInt(text(e), 10); if (Number.isInteger(n)) onChange(resize(d, n)) }} />
    <button key="u" type="button" className="fc2-btn fc2-btn--sm" data-action="more-slots" aria-label="More slots" onClick={() => onChange(resize(d, d.count + 1))}>{'+'}</button>
  </span>
}

function CustomNames({ d, onChange }: { d: ResourceDraft; onChange: (d: ResourceDraft) => void }) {
  const filled = autofill(d.custom)
  const undo = d.undo
  return <div className="fc2-res-custom">
    <div key="g" className="fc2-res-grid">
      {d.custom.map((s, j) => <input key={`s${j}`} name={`slot-${j}`} aria-label={`Slot ${j + 1}`} className="fc2-in fc2-mono" type="text" spellCheck={false} autoComplete="off"
        placeholder={`slot ${j + 1}`} value={s} onChange={(e: ChangeEvent<HTMLInputElement>) => onChange({ ...d, custom: d.custom.map((v, k) => (k === j ? text(e) : v)), undo: null })} />)}
    </div>
    <div key="a" className="fc2-res-actions">
      {filled === null ? null : <button key="f" type="button" className="fc2-btn fc2-btn--sm" data-action="autofill-slots" onClick={() => onChange({ ...d, custom: filled, undo: d.custom })}>{`Autofill from ${d.custom[0]?.trim() ?? ''}`}</button>}
      {undo === null ? null : <button key="u" type="button" className="fc2-btn fc2-btn--sm" data-action="undo-autofill" onClick={() => onChange({ ...d, custom: undo, undo: null })}>{'Undo autofill'}</button>}
    </div>
  </div>
}

function SlotNames({ d, onChange }: { d: ResourceDraft; onChange: (d: ResourceDraft) => void }) {
  if (d.naming === 'custom') return <CustomNames d={d} onChange={onChange} />
  const slots = draftSlots(d)
  return <div className="fc2-res-custom">
    {d.naming === 'start' ? <label key="s" className="fc2-field fc2-field--inline">
      <span key="l" className="fc2-label">{'First slot'}</span>
      <input key="i" name="start" className="fc2-in fc2-mono fc2-res-start" type="text" inputMode="numeric" placeholder="10001" value={d.start}
        onChange={(e: ChangeEvent<HTMLInputElement>) => onChange({ ...d, start: text(e) })} />
    </label> : null}
    <div key="p" className="fc2-res-chips" aria-label="Slot names">{slots.map((s, j) => <code key={`p${j}`} className="fc2-chip fc2-mono">{s === '' ? '?' : s}</code>)}</div>
  </div>
}

function EnvLine({ d }: { d: ResourceDraft }) {
  const env = `FACTONIO_RESOURCE_${(d.name.trim() || 'name').toUpperCase()}`
  const first = draftSlots(d)[0] || '…'
  return <p className="fc2-help fc2-res-env">{`Each hook that claims it gets ${env}=${first}${d.count > 1 ? ' (one free slot each).' : '.'}`}</p>
}

function FormBar({ d, saving, onCancel, onRemove }: { d: ResourceDraft; saving: boolean; onCancel: () => void; onRemove: () => void }) {
  const isNew = d.original === null
  const ready = d.name.trim() !== '' && draftSlots(d).every(s => s.trim() !== '')
  const busy = saving ? 'true' : 'false'
  return <div className="fc2-res-actions fc2-res-formbar">
    {isNew ? null : <button key="rm" type="button" className="fc2-btn fc2-btn--sm" data-action="remove-resource" disabled={saving} onClick={onRemove}><Glyph kind="x" />{' Remove resource'}</button>}
    <button key="c" type="button" className="fc2-btn fc2-btn--sm" data-action="cancel-resources" disabled={saving} onClick={onCancel}>{'Cancel'}</button>
    <button key="s" type="submit" className="fc2-btn fc2-btn--sm fc2-btn--pri" data-action="save-resources" disabled={saving || !ready} aria-busy={busy}>{saving ? 'Saving…' : isNew ? 'Create' : 'Save'}</button>
  </div>
}

/** The create/edit form: name, how many slots and how they are named. The server validates names on save. */
export function ResourceForm({ d, onChange, error, saving, onSubmit, onCancel, onRemove }: {
  d: ResourceDraft; onChange: (d: ResourceDraft) => void; error: string | null; saving: boolean
  onSubmit: (e: FormEvent<HTMLFormElement>) => void; onCancel: () => void; onRemove: () => void
}) {
  const label = d.original === null ? 'New shared resource' : `Edit ${d.original}`
  return <form className="fc2-res-form" data-resources-editor="true" aria-label={label} aria-busy={saving ? 'true' : 'false'} noValidate onSubmit={onSubmit}>
    <label key="nl" className="fc2-label" htmlFor="fc2-res-name">{'Name'}</label>
    <input key="n" id="fc2-res-name" name="name" className="fc2-in fc2-mono" type="text" spellCheck={false} autoComplete="off" placeholder="browser, port, gpu…" value={d.name}
      onChange={(e: ChangeEvent<HTMLInputElement>) => onChange({ ...d, name: text(e) })} />
    <span key="sl" className="fc2-label">{'Slots'}</span>
    <div key="s" className="fc2-res-actions"><SlotCount key="c" d={d} onChange={onChange} /><Seg key="m" label="Slot naming" options={NAMINGS} value={d.naming} onChange={v => onChange(setNaming(d, v as Naming))} /></div>
    <span key="ll" className="fc2-label">{d.naming === 'custom' ? 'Names' : 'Preview'}</span>
    <SlotNames key="names" d={d} onChange={onChange} />
    <EnvLine key="env" d={d} />
    {error === null ? null : <p key="e" className="fc2-err" role="alert">{error}</p>}
    <FormBar key="bar" d={d} saving={saving} onCancel={onCancel} onRemove={onRemove} />
  </form>
}
