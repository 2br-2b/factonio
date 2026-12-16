import type { PluginContext } from '@hermes/plugin-sdk'
import type { FormEvent, ReactNode } from 'react'
import { usePendingLocks } from '../../api/locks'
import { pageHref } from '../../api/routes'
import { host, useQueryClient, useState } from '../../api/runtime'
import type { ResourcesWrite } from '../../api/v2'
import { parseV2Error, putResources, v2Key } from '../../api/v2'
import { Glyph } from '../../components/Glyph'
import type { ResourcesPolicyV2, ResourcesWriteResponseV2, SharedResourceV2 } from '../../types/api.generated'
import { Section } from './policyFields'
import type { ErrorField, ResourceDraft } from './ResourceForm'
import { ResourceForm, SlotChips, draftOf, draftSlots, isNumbered, newDraft, removedBusy } from './ResourceForm'

const LOCK = 'host'
const RESOURCES_HREF = pageHref({ tab: 'resources' })

const plural = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`

function ResourceRow({ r, onEdit }: { r: SharedResourceV2; onEdit: () => void }) {
  const retiring = r.busy.filter(label => !r.slots.includes(label)).length
  return <li className="fc2-res-row" data-resource={r.name}>
    <code key="n" className="fc2-mono fc2-res-name">{r.name}</code>
    <SlotChips key="s" slots={r.slots} numbered={isNumbered(r.slots)} />
    <span key="u" className="fc2-help">{`${r.in_use} of ${r.slots.length} in use`}{r.queued > 0 ? <span key="q" className="fc2-tone" data-tone="warn">{`\u00a0· ${r.queued} waiting`}</span> : null}
      {retiring > 0 ? <span key="r" className="fc2-tone" data-tone="warn">{`\u00a0· ${plural(retiring, 'removed slot', 'removed slots')} finishing`}</span> : null}</span>
    <button key="e" type="button" className="fc2-btn fc2-btn--sm" data-action="edit-resource" aria-label={`Edit ${r.name}`} onClick={onEdit}>{'Edit'}</button>
  </li>
}

function TabSwitch({ on, saving, onToggle }: { on: boolean; saving: boolean; onToggle: () => void }) {
  return <span className="fc2-res-actions">
    <label key="l" className="fc2-field fc2-field--inline fc2-res-switch">
      <input key="i" type="checkbox" role="switch" name="resources-tab" checked={on} disabled={saving} onChange={onToggle} />
      <span key="t">{'Show Resources tab'}</span>
    </label>
    {on ? <a key="a" className="fc2-nav-link" href={RESOURCES_HREF} onClick={e => { e.preventDefault(); host.navigate(RESOURCES_HREF) }}>{'Open ↗'}</a> : null}
  </span>
}

/** Every saved resource but the draft's own, as the `PUT` body expects it. */
const othersOf = (resources: ResourcesPolicyV2, d: ResourceDraft): Record<string, readonly string[]> =>
  Object.fromEntries(resources.items.filter(r => r.name !== d.original).map(r => [r.name, r.slots]))

/** One owner write at a time; a success refreshes the policy and the Resources board. */
function useResourcesWrite(ctx: PluginContext) {
  const client = useQueryClient()
  const locks = usePendingLocks(ctx, 'resources')
  const [error, setError] = useState<{ field: ErrorField; message: string } | null>(null)
  const write = async (body: ResourcesWrite, done: string): Promise<boolean> => {
    if (!locks.claim(LOCK)) return false
    setError(null)
    let res: ResourcesWriteResponseV2
    try {
      res = await putResources(ctx, body)
    } catch (err) {
      setError({ field: 'form', message: parseV2Error(err).message })
      return false
    } finally {
      locks.release(LOCK)
    }
    for (const key of ['policy', 'resources']) client.invalidateQueries({ queryKey: v2Key(key) }).catch(() => undefined)
    host.notify({ kind: 'success', message: res.stopping > 0 ? `${done}; stopping ${plural(res.stopping, 'hook', 'hooks')}` : done })
    return true
  }
  return { write, error, setError, saving: locks.has(LOCK) }
}

/**
 * "Shared resources": the owner's host-wide slots (`settings.resources`) with live use, a form that creates or edits
 * one resource (the server validates and stores the whole set), and the owner's Resources tab switch. Absent on an
 * older backend that omits ``resources``.
 */
export function ResourcesSection({ ctx, resources }: { ctx: PluginContext; resources: ResourcesPolicyV2 | undefined }) {
  const [draft, setDraft] = useState<ResourceDraft | null>(null)
  const { write, error, setError, saving } = useResourcesWrite(ctx)
  if (resources === undefined) return null
  const open = (d: ResourceDraft | null) => { setDraft(d); setError(null) }
  const finish = (pending: Promise<boolean>) => { void pending.then(ok => { if (ok) open(null) }) }
  const save = (e: FormEvent<HTMLFormElement>, d: ResourceDraft) => {
    e.preventDefault()
    const name = d.name.trim()
    const others = othersOf(resources, d)
    if (Object.hasOwn(others, name)) setError({ field: 'name', message: `Another resource is named ${name}.` })
    else finish(write({ resources: { ...others, [name]: draftSlots(d) }, ...(d.stop && removedBusy(d, usage(d)).length > 0 ? { stop: true } : {}) }, `Saved ${name}`))
  }
  function usage(d: ResourceDraft) { return resources?.items.find(r => r.name === d.original) }
  const form = (d: ResourceDraft): ReactNode => <ResourceForm key="form" d={d} usage={usage(d)} hints={resources} onChange={next => { setDraft(next); setError(null) }} error={error} saving={saving}
    onSubmit={e => save(e, d)} onCancel={() => open(null)} onRemove={stop => finish(write({ resources: othersOf(resources, d), ...(stop ? { stop: true } : {}) }, `Removed ${d.original ?? ''}`))} />
  const toggle = () => { void write({ tab: !resources.tab }, resources.tab ? 'Resources tab hidden' : 'Resources tab shown') }
  return <Section id="fc2-pr-h" title="Shared resources" aside={<TabSwitch on={resources.tab} saving={saving} onToggle={toggle} />}>
    <p key="n" className="fc2-help">{'Hooks that claim a resource take turns for its slots across every Workstream on this host. Only the host owner can change them.'}</p>
    {resources.error === null ? null : <p key="w" className="fc2-note" data-tone="warn"><Glyph kind="dia" />{` ${resources.error}`}</p>}
    {resources.items.length === 0 && draft === null ? <p key="none" className="fc2-help">{'No shared resources are configured.'}</p> : null}
    <div key="body" className="fc2-res-body">
    <ul key="rows" className="fc2-res-rows">{resources.items.map(r => (draft?.original === r.name
      ? <li key={r.name} className="fc2-res-row fc2-res-row--edit">{form(draft)}</li>
      : <ResourceRow key={r.name} r={r} onEdit={() => open(draftOf(r.name, r.slots))} />))}</ul>
    {draft !== null && draft.original === null ? form(draft) : null}
    </div>
    {draft === null && error !== null ? <p key="e" className="fc2-err" role="alert">{error.message}</p> : null}
    {draft === null ? <button key="add" type="button" className="fc2-btn fc2-btn--sm fc2-res-add" data-action="add-resource" onClick={() => open(newDraft())}><Glyph kind="plus" />{' Add resource'}</button> : null}
  </Section>
}
