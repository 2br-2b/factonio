import type { ChangeEvent, FormEvent, KeyboardEvent } from 'react'
import { useEffect, useRef, useState } from '../../api/runtime'
import { Glyph } from '../../components/Glyph'
import { Seg } from '../../components/Seg'
import type { ResourcesPolicyV2, SharedResourceV2 } from '../../types/api.generated'

export type Naming = 'numbered' | 'named'

/**
 * The resource being created (`original` null) or edited. `named` keeps every name typed, even past `count`, so
 * fewer-then-more slots gives them back; a blank named slot takes the number shown in it (`slotNumbers`).
 */
export interface ResourceDraft {
  readonly original: string | null
  readonly name: string
  readonly count: number
  readonly naming: Naming
  readonly start: string
  readonly named: readonly string[]
  /** Stop the hooks on slots this edit removes now, instead of letting them finish first. */
  readonly stop: boolean
}

/** Which field the section's error belongs to: the name it found taken, else the whole form. */
export type ErrorField = 'name' | 'form'

const WHOLE = /^\d+$/
const NAMINGS = [{ value: 'numbered', label: 'Numbered' }, { value: 'named', label: 'Named' }] as const

/** `n` slot names counting up from a whole number (BigInt keeps very large numbers exact). */
const countUp = (first: string, n: number): string[] => Array.from({ length: n }, (_, i) => String(BigInt(first) + BigInt(i)))

/** The number each named slot shows while blank: counting up from the first slot when it is a whole number, else
 * from where the numbering starts (0 when that is not a whole number either). */
export function slotNumbers(d: ResourceDraft): string[] {
  const first = (d.named[0] ?? '').trim()
  const start = d.start.trim()
  return countUp(WHOLE.test(first) ? first : WHOLE.test(start) ? start : '0', d.count)
}

/** The slot names the draft saves; a blank numbered start leaves them blank, so the form is not finished. */
export function draftSlots(d: ResourceDraft): readonly string[] {
  if (d.naming === 'named') return slotNumbers(d).map((n, i) => (d.named[i] ?? '').trim() || n)
  return WHOLE.test(d.start.trim()) ? countUp(d.start.trim(), d.count) : Array<string>(d.count).fill('')
}

export const newDraft = (): ResourceDraft => ({ original: null, name: '', count: 1, naming: 'numbered', start: '0', named: [], stop: false })

/** True when the slots count up by one from a whole number (`0, 1, 2`, `10001, 10002`). */
export function isNumbered(slots: readonly string[]): boolean {
  const first = slots[0] ?? ''
  const run = WHOLE.test(first) ? countUp(first, slots.length) : []
  return slots.every((s, i) => s === run[i])
}

/** A saved resource reopens numbered when its slots count up from a whole number, else with its names. */
export function draftOf(name: string, slots: readonly string[]): ResourceDraft {
  const first = slots[0] ?? ''
  const numbered = isNumbered(slots)
  return { original: name, name, count: slots.length, naming: numbered ? 'numbered' : 'named', start: numbered ? first : '0', named: numbered ? [] : slots, stop: false }
}

/** Slots in use right now that the draft no longer has: their hooks finish first, or stop when the owner asks. */
export function removedBusy(d: ResourceDraft, usage: SharedResourceV2 | undefined): string[] {
  const kept = new Set(draftSlots(d))
  return (usage?.busy ?? []).filter(label => !kept.has(label))
}

/** Why Create or Save is off, or null when the draft can be sent. */
export function missingPart(d: ResourceDraft): string | null {
  if (d.name.trim() === '') return 'Name the resource to continue.'
  return d.naming === 'numbered' && !WHOLE.test(d.start.trim()) ? 'Numbering starts from a whole number.' : null
}

const text = (e: ChangeEvent<HTMLInputElement>) => String(e.target.value)
type Edit = (d: ResourceDraft) => void

function SlotCount({ d, onChange }: { d: ResourceDraft; onChange: Edit }) {
  const set = (n: number) => onChange({ ...d, count: Math.max(1, n) })
  return <span className="fc2-res-step" role="group" aria-label="Number of slots">
    <button key="d" type="button" className="fc2-btn fc2-btn--sm" data-action="fewer-slots" aria-label="Fewer slots" disabled={d.count <= 1} onClick={() => set(d.count - 1)}><Glyph kind="dash" /></button>
    <input key="n" name="count" className="fc2-in" type="number" min={1} step={1} aria-label="Number of slots" value={String(d.count)}
      onChange={(e: ChangeEvent<HTMLInputElement>) => { const n = Number.parseInt(text(e), 10); if (Number.isInteger(n)) set(n) }} />
    <button key="u" type="button" className="fc2-btn fc2-btn--sm" data-action="more-slots" aria-label="More slots" onClick={() => set(d.count + 1)}><Glyph kind="plus" /></button>
  </span>
}

// A long numbered run shows its first few and last slot so it never fills the page; named slots always show in full.
const SHOWN_HEAD = 3
const MAX_SHOWN = 6

/** Slot chips; a numbered run longer than `MAX_SHOWN` collapses to `first … last` with the count in the gap. */
export function SlotChips({ slots, numbered }: { slots: readonly string[]; numbered: boolean }) {
  const chip = (s: string, j: number) => <code key={`p${j}`} className="fc2-chip fc2-mono">{s === '' ? '—' : s}</code>
  if (!numbered || slots.length <= MAX_SHOWN) return <span className="fc2-res-chips" aria-label="Slot names">{slots.map(chip)}</span>
  const hidden = slots.length - SHOWN_HEAD - 1
  return <span className="fc2-res-chips" aria-label={`Slot names, ${slots[0] ?? ''} to ${slots[slots.length - 1] ?? ''}`}>
    {slots.slice(0, SHOWN_HEAD).map(chip)}
    <span key="gap" className="fc2-help fc2-res-gap">{`… ${hidden} more …`}</span>
    {chip(slots[slots.length - 1] ?? '', slots.length - 1)}
  </span>
}

function NamedSlots({ d, onChange }: { d: ResourceDraft; onChange: Edit }) {
  const setName = (j: number, v: string) => onChange({ ...d, named: Array.from({ length: Math.max(d.named.length, d.count) }, (_, k) => (k === j ? v : d.named[k] ?? '')) })
  return <div className="fc2-res-grid">
    {slotNumbers(d).map((n, j) => <input key={`s${j}`} name={`slot-${j}`} aria-label={`Slot ${j + 1}`} className="fc2-in fc2-mono" type="text" spellCheck={false} autoComplete="off"
      placeholder={n} value={d.named[j] ?? ''} onChange={(e: ChangeEvent<HTMLInputElement>) => setName(j, text(e))} />)}
  </div>
}

function Slots({ d, onChange, hint }: { d: ResourceDraft; onChange: Edit; hint: string }) {
  return <div className="fc2-field">
    <span key="l" className="fc2-label">{'Slots'}</span>
    <div key="c" className="fc2-res-actions">
      <SlotCount key="n" d={d} onChange={onChange} />
      <Seg key="m" label="Slot naming" options={NAMINGS} value={d.naming} onChange={v => onChange({ ...d, naming: v as Naming })} />
      {d.naming === 'numbered' ? <label key="s" className="fc2-res-actions">
        <span key="t" className="fc2-help">{'from'}</span>
        <input key="i" name="start" className="fc2-in fc2-mono fc2-res-start" type="text" inputMode="numeric" aria-label="First slot number" value={d.start}
          onChange={(e: ChangeEvent<HTMLInputElement>) => onChange({ ...d, start: text(e) })} />
      </label> : null}
    </div>
    {d.naming === 'numbered' ? <SlotChips key="p" slots={draftSlots(d)} numbered /> : <NamedSlots key="p" d={d} onChange={onChange} />}
    {d.naming === 'named' ? <p key="h" className="fc2-help">{`A blank slot takes the number shown in it. ${hint}`}</p> : null}
  </div>
}

function EnvLine({ d }: { d: ResourceDraft }) {
  const name = d.name.trim()
  const first = draftSlots(d)[0]
  if (name === '' || !first) return null
  return <p className="fc2-help">{'Each hook that claims '}<code className="fc2-mono">{name}</code>{' gets '}
    <code className="fc2-mono">{`FACTONIO_RESOURCE_${name.toUpperCase()}`}</code>{' set to the slot it holds, for example '}<code className="fc2-mono">{first}</code>{'.'}</p>
}

function ConfirmRemove({ name, usage, saving, onKeep, onRemove }: { name: string; usage: SharedResourceV2 | undefined; saving: boolean; onKeep: () => void; onRemove: (stop: boolean) => void }) {
  const inUse = usage?.in_use ?? 0
  const busy = usage === undefined || inUse + usage.queued === 0 ? '' : ` ${inUse} in use and ${usage.queued} waiting.`
  return <div className="fc2-res-actions fc2-res-formbar" role="group" aria-label="Confirm removal">
    <span key="q" className="fc2-res-grow">{`Remove ${name}?${busy} Hooks that claim it will wait until it is added back.`}</span>
    <button key="k" type="button" className="fc2-btn fc2-btn--sm" data-action="keep-resource" onClick={onKeep}>{'Keep'}</button>
    {inUse === 0
      ? <button key="r" type="button" className="fc2-btn fc2-btn--sm fc2-res-remove" data-action="confirm-remove" disabled={saving} onClick={() => onRemove(false)}>{'Remove'}</button>
      : [<button key="r" type="button" className="fc2-btn fc2-btn--sm" data-action="confirm-remove" disabled={saving} onClick={() => onRemove(false)}>{inUse === 1 ? 'Remove when it finishes' : 'Remove when they finish'}</button>,
        <button key="s" type="button" className="fc2-btn fc2-btn--sm fc2-res-remove" data-action="confirm-remove-stop" disabled={saving} onClick={() => onRemove(true)}>{inUse === 1 ? 'Remove and requeue it' : 'Remove and requeue them'}</button>]}
  </div>
}

/** The choice for slots in use that the edit removes: let their hooks finish first (default), or stop them now. */
function RemovedBusy({ d, labels, onChange }: { d: ResourceDraft; labels: readonly string[]; onChange: Edit }) {
  const n = labels.length
  const them = n === 1 ? 'it' : 'them'
  const option = (stop: boolean, title: string, detail: string) => <label key={String(stop)} className="fc2-res-choice">
    <input key="i" type="radio" name="removed-busy" checked={d.stop === stop} onChange={() => onChange({ ...d, stop })} />
    <span key="t"><span key="a" className="fc2-res-choice-t">{title}</span><span key="b" className="fc2-help">{detail}</span></span>
  </label>
  return <fieldset className="fc2-res-busy" data-removed-busy={labels.join(',')}>
    <legend key="l" className="fc2-label">{`${n === 1 ? 'A hook is' : `${n} hooks are`} using ${n === 1 ? 'a slot' : 'slots'} this change removes (${labels.join(', ')})`}</legend>
    {option(false, `Let ${them} finish`, `${n === 1 ? 'It keeps its slot' : 'They keep their slots'} until ${n === 1 ? 'its hook ends' : 'their hooks end'}. Meanwhile at most ${d.count} ${d.count === 1 ? 'slot is' : 'slots are'} in use.`)}
    {option(true, `Stop ${them} now`, `${n === 1 ? 'Its hook goes' : 'Their hooks go'} back in the queue at the front and ${n === 1 ? 'runs' : 'run'} again from the start.`)}
  </fieldset>
}

function FormBar({ d, usage, saving, onCancel, onRemove }: { d: ResourceDraft; usage: SharedResourceV2 | undefined; saving: boolean; onCancel: () => void; onRemove: (stop: boolean) => void }) {
  const [confirming, setConfirming] = useState(false)
  const missing = missingPart(d)
  if (confirming) return <ConfirmRemove name={d.original ?? ''} usage={usage} saving={saving} onKeep={() => setConfirming(false)} onRemove={onRemove} />
  return <div className="fc2-res-actions fc2-res-formbar">
    {d.original === null ? null : <button key="rm" type="button" className="fc2-btn fc2-btn--sm fc2-res-remove" data-action="remove-resource" disabled={saving} onClick={() => setConfirming(true)}>{'Remove…'}</button>}
    <span key="h" className="fc2-help fc2-res-grow" aria-live="polite">{missing ?? ''}</span>
    <button key="c" type="button" className="fc2-btn fc2-btn--sm" data-action="cancel-resources" disabled={saving} onClick={onCancel}>{'Cancel'}</button>
    <button key="s" type="submit" className="fc2-btn fc2-btn--sm fc2-btn--pri" data-action="save-resources" disabled={saving || missing !== null} aria-busy={saving ? 'true' : 'false'}>{saving ? 'Saving…' : d.original === null ? 'Create' : 'Save'}</button>
  </div>
}

function FormHead({ d, usage }: { d: ResourceDraft; usage: SharedResourceV2 | undefined }) {
  if (d.original === null) return <h4 id="fc2-res-form-h" className="fc2-res-head">{'New resource'}</h4>
  return <h4 id="fc2-res-form-h" className="fc2-res-head">{`Edit ${d.original}`}{usage === undefined ? null
    : <span key="u" className="fc2-help">{` · ${usage.in_use} of ${usage.slots.length} in use`}{usage.queued > 0 ? <span key="q" className="fc2-tone" data-tone="warn">{`\u00a0· ${usage.queued} waiting`}</span> : null}</span>}</h4>
}

function NameField({ d, hint, error, onChange }: { d: ResourceDraft; hint: string; error: string | null; onChange: Edit }) {
  const ref = useRef<HTMLInputElement | null>(null)
  useEffect(() => { try { ref.current?.focus() } catch { /* focus is best-effort */ } }, [])
  return <div className="fc2-field">
    <label key="l" className="fc2-label" htmlFor="fc2-res-name">{'Name'}</label>
    <input key="i" ref={ref} id="fc2-res-name" name="name" className="fc2-in fc2-mono fc2-res-name-in" type="text" spellCheck={false} autoComplete="off" placeholder="browser"
      aria-invalid={error === null ? undefined : 'true'} aria-describedby={error === null ? 'fc2-res-name-hint' : 'fc2-res-name-err'} value={d.name}
      onChange={(e: ChangeEvent<HTMLInputElement>) => onChange({ ...d, name: text(e) })} />
    {error === null
      ? <p key="h" id="fc2-res-name-hint" className="fc2-help">{hint}</p>
      : <p key="e" id="fc2-res-name-err" className="fc2-err" role="alert">{error}</p>}
  </div>
}

/** The create/edit form: name, how many slots and how they are named. The server validates the name on save. */
export function ResourceForm({ d, usage, hints, onChange, error, saving, onSubmit, onCancel, onRemove }: {
  d: ResourceDraft; usage: SharedResourceV2 | undefined; hints: Pick<ResourcesPolicyV2, 'name_hint' | 'slot_hint'>; onChange: Edit
  error: { field: ErrorField; message: string } | null; saving: boolean
  onSubmit: (e: FormEvent<HTMLFormElement>) => void; onCancel: () => void; onRemove: (stop: boolean) => void
}) {
  const removed = removedBusy(d, usage)
  const onKeyDown = (e: KeyboardEvent<HTMLFormElement>) => { if (e.key === 'Escape' && !saving) { e.preventDefault(); onCancel() } }
  return <form className="fc2-res-form" data-resources-editor="true" aria-labelledby="fc2-res-form-h" aria-busy={saving ? 'true' : 'false'} noValidate onSubmit={onSubmit} onKeyDown={onKeyDown}>
    <FormHead key="h" d={d} usage={usage} />
    <NameField key="n" d={d} hint={hints.name_hint} error={error?.field === 'name' ? error.message : null} onChange={onChange} />
    <Slots key="s" d={d} onChange={onChange} hint={hints.slot_hint} />
    <EnvLine key="env" d={d} />
    {removed.length === 0 ? null : <RemovedBusy key="busy" d={d} labels={removed} onChange={onChange} />}
    {error?.field === 'form' ? <p key="e" className="fc2-err" role="alert">{error.message}</p> : null}
    <FormBar key="bar" d={d} usage={usage} saving={saving} onCancel={onCancel} onRemove={onRemove} />
  </form>
}
