import type { PluginContext } from '@hermes/plugin-sdk'
import type { ChangeEvent, KeyboardEvent, RefObject } from 'react'
import { actionExecutorFor, actionId } from '../api/actions'
import { useFocusWhen } from '../api/host'
import type { InputValues } from '../api/actions'
import { useEffect, useQueryClient, useState } from '../api/runtime'
import type { V2ClientError } from '../api/v2'
import type { ActionInputV2, ActionV2 } from '../types/api.generated'
import { marked } from './Marked'

export const HOLD_MS = 1000
export const SHA_PREFIX_LEN = 7
export const SHA_MISMATCH = 'That SHA does not match'

/** The lowercase hex prefix a typed SHA must match: `expected_head_sha`, else `expected_digest`; null if not hex. */
export function shaPrefix(pins: ActionV2['pins']): string | null {
  const pin = typeof pins['expected_head_sha'] === 'string' ? pins['expected_head_sha'] : pins['expected_digest']
  if (typeof pin !== 'string') return null
  const prefix = pin.slice(0, SHA_PREFIX_LEN).toLowerCase()
  return /^[0-9a-f]{7}$/.test(prefix) ? prefix : null
}

const typedPrefix = (typed: string) => typed.trim().toLowerCase().slice(0, SHA_PREFIX_LEN)

const domId = (action: ActionV2, part: string) => `fc2-act-${actionId(action).replace(/[^A-Za-z0-9_-]+/g, '-')}-${part}`

function useActionRun(ctx: PluginContext, action: ActionV2, onDone?: (result: unknown) => void) {
  const client = useQueryClient()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<V2ClientError | null>(null)
  const [fields, setFields] = useState<Readonly<Record<string, string>>>({})
  const executor = actionExecutorFor(ctx)
  const [, setVersion] = useState(0)
  useEffect(() => executor.subscribe(() => setVersion(v => v + 1)), [executor])
  const run = async (values: InputValues): Promise<boolean> => {
    setBusy(true)
    setError(null)
    const out = await executor.run(action, values, client)
    setBusy(false)
    if (out.ok) {
      setFields({})
      onDone?.(out.result)
      return true
    }
    if (!('skipped' in out)) {
      setError(out.error)
      setFields(out.fields ?? {})
    }
    return false
  }
  return { busy: busy || executor.busy(action), error, fields, run }
}

const ErrorLine = ({ error }: { error: V2ClientError | null }) =>
  error ? <p className="fc2-err" role="alert">{marked(error.message)}</p> : null

/** `compact`: the sidebar's small buttons. */
export type ActionDensity = 'regular' | 'compact'

interface Shared {
  ctx: PluginContext
  action: ActionV2
  compact: boolean
  /** The accessible name of the main button: the action and what it acts on (unset: its label). */
  name: string | undefined
  /** Truthy (and changed): the control now in front takes focus: the main button, or an open form's first field. */
  focus: unknown
  /** Called with the served result of a successful post. */
  onDone?: ((result: unknown) => void) | undefined
  /** A `none` action also shows its consequence under the button (not only as its title). */
  explain?: boolean | undefined
  /** Show the served consequence as visible help that describes the button (a one-click action). */
  help: boolean
}

/** One ref fits whichever control takes focus: an opener, a Confirm button, or a form's first field. */
type Focusable = HTMLButtonElement & HTMLInputElement & HTMLTextAreaElement
type FocusRef = RefObject<Focusable | null>

const btn = (compact: boolean, extra = '') => `fc2-btn${compact ? ' fc2-btn--sm' : ''}${extra}`
const density = (compact: boolean) => (compact ? 'compact' : undefined)

function InputField({ id, input, value, error, onChange, inputRef }: { id: string; input: ActionInputV2; value: string; error: string | undefined; onChange: (v: string) => void; inputRef: FocusRef | undefined }) {
  const common = {
    ref: inputRef, id, className: 'fc2-in', name: input.name, value, maxLength: input.max_length, required: input.required,
    'aria-invalid': error ? 'true' as const : 'false' as const,
    onChange: (e: ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) => onChange(String(e.target.value)),
  }
  return <label className="fc2-field">
    <span key="l" className="fc2-label">
      {marked(input.label)}
      {input.required ? <span key="r" className="fc2-req">{' (required)'}</span> : null}
    </span>
    {input.type === 'multiline' ? <textarea key="i" {...common} /> : <input key="i" type="text" {...common} />}
    {error ? <span key="e" className="fc2-err">{marked(error)}</span> : null}
  </label>
}

function DisabledAction({ action, compact, name, focus }: Omit<Shared, 'ctx'>) {
  const reason = domId(action, 'reason')
  const ref = useFocusWhen<HTMLButtonElement>(focus)
  return <div className="fc2-act" data-kind={action.kind} data-state="disabled" data-density={density(compact)}>
    <button key="b" ref={ref} type="button" className={btn(compact)} disabled aria-label={name} aria-describedby={reason}>{marked(action.label)}</button>
    <p key="r" id={reason} className="fc2-act-reason">{marked(action.disabled_reason ?? 'Not available right now.')}</p>
  </div>
}

function PlainAction({ ctx, action, compact, name, focus, onDone, explain, help }: Shared) {
  const r = useActionRun(ctx, action, onDone)
  const ref = useFocusWhen<HTMLButtonElement>(focus)
  const helpId = help ? domId(action, 'help') : undefined
  return <div className="fc2-act" data-kind={action.kind} data-confirmation="none" data-density={density(compact)}>
    <button key="b" ref={ref} type="button" className={btn(compact)} data-action="run" title={help ? undefined : action.consequence_label} aria-label={name} aria-describedby={helpId} disabled={r.busy} aria-busy={r.busy ? 'true' : 'false'} onClick={() => { void r.run({}) }}>
      {marked(action.label)}
    </button>
    {help || explain === true ? <p key="c" id={helpId} className="fc2-help" data-part="consequence">{marked(action.consequence_label)}</p> : null}
    <ErrorLine key="e" error={r.error} />
  </div>
}

function ConfirmAction({ ctx, action, compact, name, focus, onDone }: Shared) {
  const [open, setOpen] = useState(false)
  const [values, setValues] = useState<Readonly<Record<string, string>>>({})
  // Bumped when the form opens or a Confirm is refused by validation: the first field takes focus.
  const [fieldFocus, setFieldFocus] = useState(0)
  const r = useActionRun(ctx, action, onDone)
  // Closed: the opener. Open: the first field, else Confirm, so a reveal reaches the open form and keeps its values.
  const ref = useFocusWhen<Focusable>(focus, fieldFocus)
  const first = action.inputs.length > 0
  if (!open) {
    return <div className="fc2-act" data-kind={action.kind} data-confirmation="confirm" data-density={density(compact)}>
      <button ref={ref} type="button" className={btn(compact)} data-action="open-confirm" aria-label={name} aria-expanded="false" onClick={() => { setOpen(true); setFieldFocus(n => n + 1) }}>{marked(action.label)}</button>
    </div>
  }
  const confirm = async () => {
    if (await r.run(values)) {
      setOpen(false)
      setValues({})
    } else {
      setFieldFocus(n => n + 1)
    }
  }
  return <div className="fc2-act fc2-confirm" data-kind={action.kind} data-confirmation="confirm" data-density={density(compact)} role="group" aria-label={name ?? action.label}>
    <p key="c" className="fc2-act-consequence">{marked(action.consequence_label)}</p>
    {action.inputs.map((input, i) => <InputField key={input.name} id={domId(action, `in-${input.name}`)} input={input} value={values[input.name] ?? ''} error={r.fields[input.name]} inputRef={i === 0 ? ref : undefined}
      onChange={v => setValues(prev => ({ ...prev, [input.name]: v }))} />)}
    <div key="row" className="fc2-act-row">
      <button key="ok" ref={first ? undefined : ref} type="button" className={btn(compact, ' fc2-btn--pri')} data-action="confirm" disabled={r.busy} onClick={() => { void confirm() }}>{'Confirm'}</button>
      <button key="no" type="button" className={btn(compact)} data-action="cancel" onClick={() => setOpen(false)}>{'Cancel'}</button>
    </div>
    <ErrorLine key="e" error={r.error} />
  </div>
}

const isHoldKey = (e: KeyboardEvent) => e.key === ' ' || e.key === 'Enter'

/** The armed 1 s hold timer; it dies with focus: window blur, a hidden page, a deps change and unmount all disarm it. */
function useHold(post: () => void, busy: boolean) {
  const [timer, setTimer] = useState<ReturnType<typeof setTimeout> | null>(null)
  useEffect(() => {
    if (timer === null) return undefined
    const doc = globalThis.document as Partial<Document> | undefined
    const drop = () => {
      clearTimeout(timer)
      setTimer(null)
    }
    const onVisibility = () => { if (doc?.visibilityState === 'hidden') drop() }
    globalThis.addEventListener?.('blur', drop)
    doc?.addEventListener?.('visibilitychange', onVisibility)
    return () => {
      clearTimeout(timer)
      globalThis.removeEventListener?.('blur', drop)
      doc?.removeEventListener?.('visibilitychange', onVisibility)
    }
  }, [timer])
  const fire = () => {
    setTimer(null)
    post()
  }
  const start = () => { if (timer === null && !busy) setTimer(setTimeout(fire, HOLD_MS)) }
  const cancel = () => {
    if (timer === null) return
    clearTimeout(timer)
    setTimer(null)
  }
  const onKey = (down: boolean) => (e: KeyboardEvent) => {
    if (!isHoldKey(e)) return
    e.preventDefault()
    if (!down) cancel()
    else if (!e.repeat) start()
  }
  return { holding: timer !== null, start, cancel, onKey }
}

function ShaField({ action, what, onMatch, inputRef }: { action: ActionV2; what: string; onMatch: () => void; inputRef: FocusRef | undefined }) {
  const [sha, setSha] = useState('')
  const prefix = shaPrefix(action.pins)
  const matches = (typed: string) => prefix !== null && typed.trim().length >= SHA_PREFIX_LEN && typedPrefix(typed) === prefix
  const onSha = (typed: string) => {
    if (matches(typed) && !matches(sha)) onMatch()
    setSha(typed)
  }
  const mismatch = sha.trim().length >= SHA_PREFIX_LEN && !matches(sha)
  return <label className="fc2-field">
    <span key="l" className="fc2-label">{`First ${SHA_PREFIX_LEN} characters of the ${what}`}</span>
    <input key="i" ref={inputRef} id={domId(action, 'sha')} type="text" className="fc2-in fc2-mono" data-action="sha" value={sha} maxLength={64} spellCheck={false} autoComplete="off" aria-invalid={mismatch ? 'true' : 'false'} onChange={e => onSha(String(e.target.value))} />
    {mismatch ? <span key="e" className="fc2-err" role="alert">{SHA_MISMATCH}</span> : null}
  </label>
}

function TypeInstead({ what, onOpen }: { what: string; onOpen: () => void }) {
  return <button type="button" className="fc2-link fc2-act-alt" data-action="type-sha" aria-expanded="false" onClick={onOpen}>{`Type ${what === 'head SHA' ? 'SHA' : 'digest'} instead`}</button>
}

/** What a typed prefix must match: the head SHA when pinned, else the digest. */
const pinWhat = (pins: ActionV2['pins']) => (typeof pins['expected_head_sha'] === 'string' ? 'head SHA' : 'digest')

function HoldAction({ ctx, action, compact, name, focus, onDone }: Shared) {
  const r = useActionRun(ctx, action, onDone)
  const hold = useHold(() => { void r.run({}) }, r.busy)
  // The typed alternative sits behind "Type SHA instead" at every density, so the row stays one button high; the
  // opened field takes focus (and keeps it on a reveal, its typed text kept), otherwise the hold button does.
  const [typing, setTyping] = useState(false)
  const typed = shaPrefix(action.pins) !== null
  const fieldOpen = typed && typing
  const ref = useFocusWhen<Focusable>(focus, fieldOpen)
  const help = domId(action, 'help')
  const what = pinWhat(action.pins)
  const holdButton = <button key="b" ref={fieldOpen ? undefined : ref} type="button" className={btn(compact, ' fc2-hold')} data-action="hold" data-holding={hold.holding ? 'true' : 'false'} disabled={r.busy} aria-label={name} aria-describedby={help}
    onPointerDown={hold.start} onPointerUp={hold.cancel} onPointerLeave={hold.cancel} onPointerCancel={hold.cancel} onBlur={hold.cancel} onKeyDown={hold.onKey(true)} onKeyUp={hold.onKey(false)}>
    {marked(action.label)}
  </button>
  return <div className="fc2-act" data-kind={action.kind} data-confirmation="hold_or_sha" data-density={density(compact)}>
    <div key="row" className="fc2-act-row">{holdButton}{typed && !typing ? <TypeInstead key="alt" what={what} onOpen={() => setTyping(true)} /> : null}</div>
    <p key="h" id={help} className="fc2-help">{marked(`${action.consequence_label} Press and hold for 1 second.`)}</p>
    {fieldOpen ? <ShaField key="s" action={action} what={what} onMatch={() => { void r.run({}) }} inputRef={ref} /> : null}
    <ErrorLine key="e" error={r.error} />
  </div>
}

/**
 * One server-served `ActionV2`: label and consequence from the descriptor; `none` posts on click, `confirm`
 * opens an inline confirm step with its `inputs[]`, `hold_or_sha` posts after a 1 s hold or a typed SHA
 * prefix (the typed field behind a `Type SHA instead` toggle; `density="compact"`: small buttons). A disabled
 * action shows its server `disabled_reason`; any unknown confirmation confirms. `target` names what the action
 * acts on in the main button's accessible name; a changed truthy `focus` focuses that button (an open form: its
 * first field, else Confirm). `onDone` receives a successful post's served result; `explain` shows a `none`
 * action's consequence under its button; `help`: a one-click action shows its consequence as visible text
 * describing the button.
 */
export function ActionControl({ ctx, action, density: d = 'regular', target, focus, onDone, explain, help = false }: { ctx: PluginContext; action: ActionV2; density?: ActionDensity; target?: string | undefined; focus?: unknown
  onDone?: (result: unknown) => void; explain?: boolean; help?: boolean }) {
  const shared: Shared = { ctx, action, compact: d === 'compact', name: target ? `${action.label}: ${target}` : undefined, focus, onDone, explain, help }
  if (!action.enabled) return <DisabledAction {...shared} />
  if (action.confirmation === 'none') return <PlainAction {...shared} />
  if (action.confirmation === 'hold_or_sha') return <HoldAction {...shared} />
  return <ConfirmAction {...shared} />
}
