// One reviewer's inline form in the Specialist reviewers drawer: ID (typed once, then fixed), Name, Role, Model (inherit
// the Code Check model or choose one) and Brief. Only "this field is empty" is checked here; the route validates.
import type { ChangeEvent, ReactNode } from 'react'
import { useFocusWhen } from '../../api/host'
import { fieldsOf } from './reviewerDraft'
import type { FieldErrors, ReviewerField, Row } from './reviewerDraft'

/** The levels offered for a chosen model (the `options` precedent of `policyFields.tsx`); `PATCH` validates. */
export const EFFORTS: readonly string[] = ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra']

const ROLE_HELP: Readonly<Record<string, string>> = { required: 'Publish and landing wait for its Verdict.', advisory: 'Its Verdict is shown and never waited for.' }
const ID_HELP = 'Lowercase letters, digits and hyphens. It cannot be changed later.'
const BRIEF_HELP = 'What this reviewer checks and when it rejects, in plain words. Up to 8,000 characters.'

export interface FormProps {
  readonly idBase: string
  readonly row: Row
  readonly errors: FieldErrors
  /** `Inherit (Code Check: <model>)`, with the served Code Check model when the policy serves one. */
  readonly inheritLabel: string
  readonly onChange: (field: ReviewerField, value: string) => void
  readonly onDone: () => void
  readonly onDrop: () => void
}

interface FieldProps { id: string; label: string; optional?: boolean; dirty?: boolean; help?: string | undefined; error?: string | undefined; children: ReactNode }

function Field({ id, label, optional = false, dirty = false, help, error, children }: FieldProps) {
  return <div className="fc2-field" data-dirty={dirty ? 'true' : 'false'}>
    <label key="l" className="fc2-label" htmlFor={id}>
      {label}
      {optional ? <span key="o" className="fc2-req">{' (optional)'}</span> : null}
      {dirty ? <span key="c" className="fc2-changed">{' · changed'}</span> : null}
    </label>
    {children}
    {error === undefined ? help === undefined ? null : <span key="h" className="fc2-help">{help}</span> : <span key="e" className="fc2-err" id={`${id}-err`}>{error}</span>}
  </div>
}

type Change = (e: ChangeEvent<HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement>) => void

/** The props every control of `field` shares: id, name, value, its error wiring and the change handler. */
function control(p: FormProps, field: ReviewerField, mono = false) {
  const id = `${p.idBase}-${field}`
  const invalid = p.errors[field] !== undefined
  const onChange: Change = e => p.onChange(field, String(e.target.value))
  return { id, name: field, className: mono ? 'fc2-in fc2-mono' : 'fc2-in', value: p.row.fields[field], onChange,
    'aria-invalid': invalid ? 'true' as const : 'false' as const, 'aria-describedby': invalid ? `${id}-err` : undefined }
}

/** Whether `field` differs from the stored reviewer (never for one this draft adds). */
function dirtyOf(row: Row): (field: ReviewerField) => boolean {
  const stored = row.stored === null ? null : fieldsOf(row.stored)
  return field => stored !== null && stored[field] !== row.fields[field]
}

function IdAndName({ p, first }: { p: FormProps; first: { current: HTMLInputElement | null } }) {
  const dirty = dirtyOf(p.row)
  const name = control(p, 'name')
  return <div className="fc2-rv-pair">
    {p.row.stored === null
      ? <Field key="id" id={`${p.idBase}-id`} label="ID" help={ID_HELP} error={p.errors.id}><input ref={first} type="text" spellCheck={false} {...control(p, 'id', true)} /></Field>
      : <Field key="id" id={`${p.idBase}-id`} label="ID" help="An ID cannot be changed."><span className="fc2-rv-id"><code className="fc2-mono">{p.row.fields.id}</code></span></Field>}
    <Field key="name" id={name.id} label="Name" dirty={dirty('name')} error={p.errors.name}><input ref={p.row.stored === null ? undefined : first} type="text" {...name} /></Field>
  </div>
}

function RoleAndModel({ p }: { p: FormProps }) {
  const dirty = dirtyOf(p.row)
  const role = control(p, 'role')
  const model = control(p, 'selection')
  return <div className="fc2-rv-pair">
    <Field key="role" id={role.id} label="Role" dirty={dirty('role')} help={ROLE_HELP[p.row.fields.role]}>
      <select {...role}><option key="r" value="required">{'Required'}</option><option key="a" value="advisory">{'Advisory'}</option></select>
    </Field>
    <Field key="model" id={model.id} label="Model" dirty={dirty('selection')} error={p.errors.selection}>
      <select {...model}><option key="i" value="inherit">{p.inheritLabel}</option><option key="c" value="chosen">{'Choose a model'}</option></select>
    </Field>
  </div>
}

function ChosenModel({ p }: { p: FormProps }) {
  const dirty = dirtyOf(p.row)
  const [provider, model, effort] = [control(p, 'provider', true), control(p, 'model', true), control(p, 'effort')]
  const extra = effort.value !== '' && !EFFORTS.includes(effort.value) ? [effort.value] : []
  return <div className="fc2-rv-pair">
    <Field key="p" id={provider.id} label="Provider" optional dirty={dirty('provider')} error={p.errors.provider}><input type="text" spellCheck={false} {...provider} /></Field>
    <Field key="m" id={model.id} label="Model name" dirty={dirty('model')} error={p.errors.model}><input type="text" spellCheck={false} {...model} /></Field>
    <Field key="e" id={effort.id} label="Reasoning effort" optional dirty={dirty('effort')} error={p.errors.effort}>
      <select {...effort}>
        <option key="__default" value="">{'Model default'}</option>
        {[...EFFORTS, ...extra].map(v => <option key={v} value={v}>{v}</option>)}
      </select>
    </Field>
  </div>
}

/** The open form of one reviewer row; it takes focus on its first field when it opens. */
export function ReviewerForm(p: FormProps) {
  const first = useFocusWhen<HTMLInputElement>(p.row.key)
  const brief = control(p, 'brief')
  return <fieldset className="fc2-rv-form" data-form={p.row.stored === null ? 'add' : 'edit'}>
    <IdAndName key="a" p={p} first={first} />
    <RoleAndModel key="b" p={p} />
    {p.row.fields.selection === 'chosen' ? <ChosenModel key="c" p={p} /> : null}
    <Field key="brief" id={brief.id} label="Brief" dirty={dirtyOf(p.row)('brief')} help={BRIEF_HELP} error={p.errors.brief}><textarea {...brief} /></Field>
    <div key="acts" className="fc2-act-row">
      <button key="d" type="button" className="fc2-btn fc2-btn--sm" data-action="done-reviewer" onClick={p.onDone}>{'Done'}</button>
      {p.row.stored === null ? <button key="x" type="button" className="fc2-btn fc2-btn--sm fc2-btn--ghost" data-action="drop-reviewer" onClick={p.onDrop}>{'Discard this reviewer'}</button> : null}
    </div>
  </fieldset>
}
