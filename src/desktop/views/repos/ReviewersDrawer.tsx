// A repository card's `Specialist reviewers` drawer (`GET /v2/repos/{slug}` `specialist_policy`): the stored reviewers,
// an owner's draft of adds, edits and removals, and one confirmed `PATCH /repos/{slug}` with the full list and the
// digest the draft was based on. A refresh never moves a draft's base: when the served list moved under it (or a save
// was refused with `409`) the draft is held until the owner applies it to the current list or discards it. The
// required revision is never predicted here: the served one is shown, and the save answer serves the new one.
import type { PluginContext } from '@hermes/plugin-sdk'
import type { FormEvent } from 'react'
import { isStaleState, refreshStale } from '../../api/actions'
import { useFocusWhen } from '../../api/host'
import { useStatusQuery, useV2Query } from '../../api/live'
import { usePendingLocks } from '../../api/locks'
import { patchSpecialistReviewers } from '../../api/repos'
import type { SpecialistPolicySaved } from '../../api/repos'
import { host, useQueryClient, useRef, useState } from '../../api/runtime'
import { V2_KEY, getRepo, parseV2Error, v2Key } from '../../api/v2'
import type { V2ClientError } from '../../api/v2'
import { CapabilityGate, CapabilityNotice } from '../../components/Capability'
import { ScreenState } from '../../components/ScreenState'
import { plural } from '../../pure/formatters'
import type { RepoDetailV2, SpecialistPolicyV2 } from '../../types/api.generated'
import { GuardBar, SaveBar, closeOnEscape, useCloseFor, useGuardedClose } from './EditorBars'
import type { CloseRequest } from './EditorBars'
import { EMPTY_DRAFT, NEW_REVIEWER, anchored, blankErrors, changeCount, changeLines, draftRows, inConflict, rebased, reviewersBody, serverField, toggleRemoved, withFields } from './reviewerDraft'
import type { Base, Draft, FieldErrors, RowHandlers } from './reviewerDraft'
import { ReviewerList } from './ReviewerRows'

export const CAPABILITY = 'specialist_reviewers'
export const MAX_REVIEWERS = 8
const SURFACE = 'Editing specialist reviewers'
const LEAD = 'Each reviewer runs as its own Card on every Verify round. Publish and landing wait for required reviewers, never for advisory ones.'
const AT_LIMIT = `A repository can have ${MAX_REVIEWERS} reviewers. Remove one to add another.`
const CONFLICT = 'These reviewers were changed elsewhere while you edited. Your draft is kept and still shows your version. Apply your changes to the current list, or discard them, before you save.'
export const REVISION_RULE = 'Adding or removing a required reviewer, or changing its role, brief or model, changes the required revision. Changes verified before that then need a full Verify before they can publish or land.'

export interface DrawerProps {
  readonly ctx: PluginContext
  readonly slug: string
  readonly name: string
  readonly onClose: () => void
  /** Receives the editor's close request (it asks first when a draft would be dropped). */
  readonly closeRef: { current: CloseRequest | null }
}

/** The drawer shell; until the editor (with its draft) takes the close over, the card closes it at once. */
export function ReviewersDrawer(p: DrawerProps) {
  const { status } = useStatusQuery(p.ctx)
  return <section className="fc2-drawer" data-drawer="reviewers" aria-label={`Specialist reviewers of ${p.name}`}>
    <div key="head" className="fc2-drawer-head"><h4 className="fc2-drawer-t">{'Specialist reviewers'}</h4></div>
    <CapabilityGate key="gate" status={status} requires={[CAPABILITY]} surface={SURFACE}>{() => <ReviewersBody {...p} />}</CapabilityGate>
  </section>
}

function ReviewersBody(p: DrawerProps) {
  const { query, paused } = useV2Query<RepoDetailV2>(p.ctx, { queryKey: v2Key('repos', p.slug), queryFn: () => getRepo(p.ctx, p.slug) })
  return <ScreenState query={query} paused={paused}>
    {d => (d.specialist_policy == null ? <CapabilityNotice surface={SURFACE} missing={[CAPABILITY]} /> : <ReviewersEditor {...p} policy={d.specialist_policy} />)}
  </ScreenState>
}

/** The served Code Check model an inheriting reviewer runs on (every inheriting reviewer is served the same one). */
const codeCheckModel = (policy: SpecialistPolicyV2): string | null =>
  policy.reviewers.find(r => r.model.selection === 'inherit')?.resolved_model.model ?? null

type Notice = { kind: 'error'; text: string } | { kind: 'saved'; saved: SpecialistPolicySaved } | null

const short = (v: string | null | undefined) => (v == null ? 'none' : v.slice(0, 12))

/** The served current required revision (never the draft's base digest, never a save answer). */
function CurrentRevision({ revision }: { revision: string | null }) {
  return <p className="fc2-facts" data-field="required-revision">
    <span key="l">{'Required revision'}</span>
    <span key="v">{revision === null ? 'None: no reviewer is required' : <code className="fc2-mono" title={revision}>{short(revision)}</code>}</span>
  </p>
}

/** The held draft's two explicit ways out; saving waits for one of them. */
function ConflictNote({ onApply, onDiscard }: { onApply: () => void; onDiscard: () => void }) {
  return <div className="fc2-note fc2-rv-conflict" data-tone="warn" role="status" data-conflict="true">
    <p key="t">{CONFLICT}</p>
    <button key="a" type="button" className="fc2-btn fc2-btn--sm" data-action="apply-current" onClick={onApply}>{'Apply my changes to the current list'}</button>
    <button key="d" type="button" className="fc2-btn fc2-btn--sm" data-action="discard-draft" onClick={onDiscard}>{'Discard my changes'}</button>
  </div>
}

function SavedNote({ saved }: { saved: SpecialistPolicySaved }) {
  const from = saved.old_required_policy_revision ?? null
  const to = saved.required_policy_revision ?? null
  if (from === to) return <p className="fc2-help" role="status" data-saved="same">{'Saved. The required revision is unchanged, so verified Changes keep their results.'}</p>
  return <p className="fc2-note" data-tone="warn" role="status" data-saved="changed">
    {`Saved. The required revision changed from ${short(from)} to ${short(to)}: Changes verified before now need a full Verify before they can publish or land.`}
  </p>
}

function ConfirmBar({ name, lines, onKeep }: { name: string; lines: readonly string[]; onKeep: () => void }) {
  const first = useFocusWhen<HTMLButtonElement>(true)
  return <div className="fc2-savebar" role="alertdialog" aria-label="Save reviewers?" data-guard="true">
    <span key="t" className="fc2-savebar-t">{`Save ${plural(lines.length, 'change', 'changes')} to the reviewers of ${name}?`}</span>
    <ul key="l" className="fc2-rv-changes">{lines.map(l => <li key={l}>{l}</li>)}</ul>
    <p key="r">{REVISION_RULE}</p>
    <button key="k" ref={first} type="button" className="fc2-btn fc2-btn--sm" data-action="keep-editing" onClick={onKeep}>{'Keep editing'}</button>
    <button key="s" type="submit" className="fc2-btn fc2-btn--sm fc2-btn--pri" data-action="confirm-save">{'Save reviewers'}</button>
  </div>
}

const servedOf = (policy: SpecialistPolicyV2): Base => ({ digest: policy.policy_digest, reviewers: policy.reviewers })

/** The draft, the open form, its errors and the save notice of one drawer. */
function useEditorState(policy: SpecialistPolicyV2) {
  const [draft, setDraft] = useState<Draft>(EMPTY_DRAFT)
  const [open, setOpen] = useState<string | null>(null)
  const [errors, setErrors] = useState<FieldErrors>({})
  const [notice, setNotice] = useState<Notice>(null)
  const [confirm, setConfirm] = useState(false)
  const seq = useRef(0)
  const rows = draftRows(policy.reviewers, draft)
  const conflict = inConflict(draft, policy.policy_digest)
  const edit = (next: Draft) => { setDraft(anchored(next, servedOf(policy))); setConfirm(false); setNotice(n => (n?.kind === 'saved' ? null : n)) }
  /** Hold the draft after a `409`: its base stays, and saving waits for the owner's choice. */
  const hold = () => setDraft(d => (d.base === null ? d : { ...d, base: { ...d.base, refused: true } }))
  /** The owner's way out of a conflict: `next` (the draft over the current list, or none), with the form closed. */
  const resolve = (next: Draft) => { edit(next); setNotice(null); setOpen(null); setErrors({}) }
  /** Leave the open form when its required fields are filled, then run `next`; false (errors shown) otherwise. */
  const leave = (next: () => void): boolean => {
    const row = rows.find(r => r.key === open)
    const blank = row === undefined ? {} : blankErrors(row.fields)
    if (Object.keys(blank).length > 0) { setErrors(blank); return false }
    setErrors({})
    next()
    return true
  }
  return { draft, rows, conflict, open, setOpen, errors, setErrors, notice, setNotice, confirm, setConfirm, edit, hold, resolve, leave, seq }
}

type EditorState = ReturnType<typeof useEditorState>

interface SaveDeps { ctx: PluginContext; slug: string; name: string; policy: SpecialistPolicyV2; s: EditorState }

/** A refused save keeps the draft: a field the `422` names opens with the message beside it, anything else is a line. */
function onRefused(s: EditorState, error: V2ClientError): void {
  const at = error.status === 422 ? serverField(error.message, s.rows) : null
  s.setConfirm(false)
  s.setNotice({ kind: 'error', text: error.message })
  if (error.status === 409) s.hold()
  if (at === null) return
  s.setOpen(at.row)
  s.setErrors({ [at.field]: error.message })
}

/** The one save: single-flight per repository across drawers and tabs; the draft clears only when the route saved it. */
function useSave({ ctx, slug, name, policy, s }: SaveDeps) {
  const client = useQueryClient()
  const locks = usePendingLocks(ctx, 'repo-reviewers')
  const save = async () => {
    if (s.conflict || !locks.claim(slug)) return
    try {
      const saved = await patchSpecialistReviewers(ctx, slug, reviewersBody(s.rows), s.draft.base?.digest ?? policy.policy_digest)
      s.edit(EMPTY_DRAFT)
      s.setOpen(null)
      s.setNotice({ kind: 'saved', saved: saved ?? {} })
      host.notify({ kind: 'success', message: `Saved the reviewers of ${name}` })
      client.invalidateQueries({ queryKey: V2_KEY }).catch(() => undefined)
    } catch (err) {
      const error = parseV2Error(err)
      if (isStaleState(error)) refreshStale(client, error.message)
      onRefused(s, error)
    } finally {
      locks.release(slug)
    }
  }
  return { saving: locks.has(slug), save }
}

type EditorProps = DrawerProps & { policy: SpecialistPolicyV2 }

/** Submit: from the draft it opens the confirmation; from the confirmation it saves. */
function submitter(s: EditorState, save: () => Promise<void>) {
  return (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault()
    if (s.confirm) { void save(); return }
    if (s.conflict || changeCount(s.rows) === 0) return
    s.leave(() => { s.setOpen(null); s.setConfirm(true) })
  }
}

function ReviewersEditor(p: EditorProps) {
  const s = useEditorState(p.policy)
  const { saving, save } = useSave({ ctx: p.ctx, slug: p.slug, name: p.name, policy: p.policy, s })
  const count = changeCount(s.rows)
  const guarded = useGuardedClose(count, saving, p.onClose)
  useCloseFor(p.closeRef, guarded.close)
  const editable = p.policy.editable
  return <form className="fc2-rv-editor" aria-busy={saving ? 'true' : 'false'} noValidate onSubmit={submitter(s, save)} onKeyDown={closeOnEscape(() => guarded.close())}>
    <p key="lead" className="fc2-help">{LEAD}</p>
    <CurrentRevision key="rev" revision={p.policy.required_policy_revision} />
    {p.policy.valid ? null : <p key="inv" className="fc2-note" data-tone="warn" role="status">{`The stored reviewers are invalid: ${p.policy.error ?? 'unreadable.'} Verify, publish and landing stay blocked for this repository until they are fixed.`}</p>}
    {editable ? null : <p key="ro" className="fc2-help" data-readonly="true">{p.policy.edit_disabled_reason ?? 'Read-only here.'}</p>}
    <fieldset key="f" className="fc2-rv-set" disabled={saving || s.conflict}>
      <ReviewerList key="list" slug={p.slug} rows={s.rows} editable={editable} open={s.open} errors={s.errors} codeCheck={codeCheckModel(p.policy)} handlers={handlers(s)} />
      {editable ? <AddReviewer key="add" s={s} /> : null}
    </fieldset>
    {editable ? <EditorFoot key="foot" name={p.name} s={s} count={count} saving={saving} guarded={guarded} served={servedOf(p.policy)} /> : null}
  </form>
}

function handlers(s: EditorState): RowHandlers {
  return {
    edit: row => { s.leave(() => s.setOpen(row.key)) },
    remove: row => { s.edit(toggleRemoved(s.draft, row)); if (s.open === row.key) { s.setOpen(null); s.setErrors({}) } },
    change: (row, field, value) => {
      s.edit(withFields(s.draft, row, { ...row.fields, [field]: value }))
      s.setErrors(e => { const { [field]: _gone, ...rest } = e; return rest })
    },
    done: () => s.leave(() => s.setOpen(null)),
    drop: row => { s.edit(toggleRemoved(s.draft, row)); s.setOpen(null); s.setErrors({}) },
  }
}

function AddReviewer({ s }: { s: EditorState }) {
  const full = s.rows.filter(r => r.mark !== 'removed').length >= MAX_REVIEWERS
  const add = () => { s.leave(() => {
    const key = `new:${++s.seq.current}`
    s.edit({ ...s.draft, added: [...s.draft.added, { key, fields: NEW_REVIEWER }] })
    s.setOpen(key)
  }) }
  return <div className="fc2-act" data-state={full ? 'disabled' : undefined}>
    <button key="b" type="button" className="fc2-btn fc2-btn--sm" data-action="add-reviewer" disabled={full} onClick={add}>{'Add reviewer'}</button>
    {full ? <p key="r" className="fc2-act-reason">{AT_LIMIT}</p> : null}
  </div>
}

interface FootProps { name: string; s: EditorState; count: number; saving: boolean; guarded: ReturnType<typeof useGuardedClose>; served: Base }

/** The refusal or saved line, then the one bar: confirmation, discard question or save bar. */
function EditorFoot({ name, s, count, saving, guarded, served }: FootProps) {
  const bar = s.confirm && count > 0 && !s.conflict
    ? <ConfirmBar key="bar" name={name} lines={changeLines(s.rows)} onKeep={() => s.setConfirm(false)} />
    : guarded.guard
      ? <GuardBar key="bar" count={count} onKeep={guarded.keep} onDiscard={guarded.discard} />
      : <SaveBar key="bar" count={count} saving={saving} held={s.conflict} onClose={() => guarded.close()} label="Save reviewers" action="save-reviewers" />
  return <>
    {s.notice?.kind === 'error' ? <p key="err" className="fc2-err" role="alert">{s.notice.text}</p> : null}
    {s.notice?.kind === 'saved' ? <SavedNote key="saved" saved={s.notice.saved} /> : null}
    {s.conflict ? <ConflictNote key="conflict" onApply={() => s.resolve(rebased(s.draft, served, () => `new:${++s.seq.current}`))} onDiscard={() => s.resolve(EMPTY_DRAFT)} /> : null}
    {bar}
  </>
}
