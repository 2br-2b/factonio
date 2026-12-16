import type { PluginContext } from '@hermes/plugin-sdk'
import type { ChangeEvent, FormEvent } from 'react'
import { patchRepo } from '../../api/repos'
import type { RepoPatchValue } from '../../api/repos'
import { usePendingLocks } from '../../api/locks'
import { host, useQueryClient, useState } from '../../api/runtime'
import { parseV2Error, v2Key } from '../../api/v2'
import type { PolicyFieldV2, RepoV2 } from '../../types/api.generated'
import { GuardBar, SaveBar, closeOnEscape, useCloseFor, useGuardedClose } from './EditorBars'
import type { CloseRequest } from './EditorBars'
import { POLICY_FIELDS, fmtPolicyValue, servedPolicyFields } from './policyFields'
import type { PolicyFieldSpec, PolicyKey } from './policyFields'

/** Field -> the user's selection, only for fields the user changed; `''` means Inherit (clearable fields). */
export type RepoEdits = Partial<Record<PolicyKey, string>>

/**
 * The select value the live snapshot implies: the stored override (valid or not), else `''` (Inherit) for a
 * clearable field or the effective value for a mandatory one (`''` only when nothing is served).
 */
export function liveChoice(spec: PolicyFieldSpec, field: PolicyFieldV2): string {
  if ((field.source === 'repo' || field.source === 'invalid') && field.value !== null) return String(field.value)
  return spec.clearable === true || field.effective === null ? '' : String(field.effective)
}

/** `v` as a number only when it is a decimal integer JS represents exactly (never a rounded neighbour), else null. */
function exactInt(v: string): number | null {
  if (!/^\d+$/.test(v) || BigInt(v) > BigInt(Number.MAX_SAFE_INTEGER)) return null
  return Number(v)
}

/**
 * Why each edit cannot be saved: a mandatory field left empty, or a numeric field that is not a whole number
 * from 1 to Number.MAX_SAFE_INTEGER. Save refuses while any is listed, so a dirty edit is never silently dropped.
 */
export function editErrors(edits: RepoEdits): string[] {
  const errors: string[] = []
  for (const f of POLICY_FIELDS) {
    const v = edits[f.key]
    if (v === undefined) continue
    if (f.numeric === true && !/^[1-9]\d*$/.test(v)) errors.push(`${f.label} must be a positive integer.`)
    else if (f.numeric === true && exactInt(v) === null) errors.push(`${f.label} must be ${Number.MAX_SAFE_INTEGER} or less.`)
    else if (v === '' && f.clearable !== true) errors.push(`${f.label} is required.`)
  }
  return errors
}

/** The PATCH body of `edits`: Inherit is `null` (clearable fields only), a numeric field an exact whole number, anything else as typed. */
export function editsBody(edits: RepoEdits): Record<string, RepoPatchValue> {
  const body: Record<string, RepoPatchValue> = {}
  for (const f of POLICY_FIELDS) {
    const v = edits[f.key]
    if (v === undefined) continue
    body[f.key] = v === '' && f.clearable === true ? null : f.numeric === true ? exactInt(v) ?? v : v
  }
  return body
}

/** Choosing the live value again drops the edit, so the field follows later refreshes again. */
export function applyEdit(edits: RepoEdits, key: PolicyKey, value: string, live: string): RepoEdits {
  const next: RepoEdits = { ...edits }
  if (value === live) delete next[key]
  else next[key] = value
  return next
}

function FieldControl({ slug, spec, field, value, dirty, onChange }: { slug: string; spec: PolicyFieldSpec; field: PolicyFieldV2; value: string; dirty: boolean; onChange: (v: string) => void }) {
  // Several repository editors can be open at once, so ids carry the slug (as the card heading id does).
  const id = `fc2-pe-${slug}-${spec.key}`
  const extra = value !== '' && !spec.options.includes(value) ? [value] : []
  return <div className="fc2-field" data-field={spec.key} data-dirty={dirty ? 'true' : 'false'}>
    <label key="l" className="fc2-label" htmlFor={id}>
      {spec.label}
      {dirty ? <span key="c" className="fc2-changed">{' · changed'}</span> : null}
    </label>
    {spec.numeric === true
      ? <input key="s" id={id} name={spec.key} className="fc2-in" type="number" min={1} step={1} inputMode="numeric" value={value} onChange={(e: ChangeEvent<HTMLInputElement>) => onChange(String(e.target.value))} />
      : <select key="s" id={id} name={spec.key} className="fc2-in" value={value} onChange={(e: ChangeEvent<HTMLSelectElement>) => onChange(String(e.target.value))}>
        {spec.clearable === true
          ? <option key="__inherit" value="">{`Inherit (global: ${fmtPolicyValue(field.inherited)})`}</option>
          : value === '' ? <option key="__unset" value="" disabled>{'—'}</option> : null}
        {[...spec.options, ...extra].map(o => <option key={o} value={o}>{o}</option>)}
      </select>}
    {field.source === 'invalid' ? <span key="w" className="fc2-err">{`Invalid value · using ${fmtPolicyValue(field.effective)}`}</span> : null}
  </div>
}

/** One `FieldControl` per served policy field: the user's edit, else the live choice; an edit hides the guard. */
function fieldControls(repo: RepoV2, edits: RepoEdits, setEdits: (update: (prev: RepoEdits) => RepoEdits) => void, keepEditing: () => void) {
  return servedPolicyFields(repo).map(([spec, field]) => {
    const live = liveChoice(spec, field)
    const value = edits[spec.key] ?? live
    return <FieldControl key={spec.key} slug={repo.slug} spec={spec} field={field} value={value} dirty={spec.key in edits} onChange={v => {
      setEdits(prev => applyEdit(prev, spec.key, v, live))
      keepEditing()
    }} />
  })
}

/**
 * Per-repository policy editor. Untouched fields always show the live (possibly refreshed) snapshot; edited
 * fields keep the user's choice across background refreshes. Save PATCHes only the edited fields.
 */
export interface RepoPolicyEditorProps {
  readonly ctx: PluginContext
  readonly repo: RepoV2
  readonly name: string
  readonly onClose: () => void
  /** Receives this editor's close (it asks first when a draft would be dropped), for the card's other buttons. */
  readonly closeRef?: { current: CloseRequest | null } | undefined
}

export function RepoPolicyEditor({ ctx, repo, name, onClose, closeRef }: RepoPolicyEditorProps) {
  const client = useQueryClient()
  const [edits, setEdits] = useState<RepoEdits>({})
  const [error, setError] = useState<string | null>(null)
  const locks = usePendingLocks(ctx, 'repo-policy')
  const saving = locks.has(repo.slug)
  const count = Object.keys(edits).length
  const guarded = useGuardedClose(count, saving, onClose)
  useCloseFor(closeRef, guarded.close)
  const save = async (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault()
    if (count === 0) return
    const invalid = editErrors(edits)
    if (invalid.length > 0) {
      setError(invalid.join(' '))
      return
    }
    if (!locks.claim(repo.slug)) return
    setError(null)
    try {
      await patchRepo(ctx, repo.slug, editsBody(edits))
    } catch (err) {
      setError(parseV2Error(err).message)
      return
    } finally {
      locks.release(repo.slug)
    }
    client.invalidateQueries({ queryKey: v2Key('repos') }).catch(() => undefined)
    host.notify({ kind: 'success', message: `Saved policy for ${name}` })
    setEdits({})
    onClose()
  }
  const onKeyDown = closeOnEscape(() => guarded.close())
  return <form className="fc2-drawer fc2-editor" data-editor={repo.slug} aria-label={`Edit policy for ${name}`} aria-busy={saving ? 'true' : 'false'} noValidate onSubmit={e => { void save(e) }} onKeyDown={onKeyDown}>
    <fieldset key="f" className="fc2-form-grid" disabled={saving}>
      {fieldControls(repo, edits, setEdits, guarded.keep)}
    </fieldset>
    {error === null ? null : <p key="e" className="fc2-err" role="alert">{error}</p>}
    {guarded.guard
      ? <GuardBar key="bar" count={count} onKeep={guarded.keep} onDiscard={guarded.discard} />
      : <SaveBar key="bar" count={count} saving={saving} onClose={() => guarded.close()} label="Save policy" action="save-policy" />}
  </form>
}
