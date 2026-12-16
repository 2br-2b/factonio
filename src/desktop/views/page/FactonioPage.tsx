import type { PluginContext } from '@hermes/plugin-sdk'
import type { KeyboardEvent } from 'react'
import { navigatePage, resolveTab, useRoute } from '../../api/routes'
import type { PageTab } from '../../api/routes'
import { useRef } from '../../api/runtime'
import { INSIGHTS_TAB } from './InsightsTab'
import { LEDGER_TAB } from './LedgerTab'
import { RESOURCES_TAB, useResourcesTabShown } from './ResourcesTab'
import { SETTINGS_TAB } from './SettingsTab'
import type { PageTabSpec } from './tabSpec'
import { WORK_TAB } from './WorkTab'

/** Tab order Work · Ledger · Insights · Resources · Settings; unshipped tabs are hidden, and Resources shows only
 * while the owner turns it on (``settings.resources_tab``). */
export const TABS: readonly PageTabSpec[] = [WORK_TAB, LEDGER_TAB, INSIGHTS_TAB, RESOURCES_TAB, SETTINGS_TAB]

function useVisibleTabs(ctx: PluginContext): readonly PageTabSpec[] {
  const resources = useResourcesTabShown(ctx)
  return TABS.filter(t => t.shipped && (t.id !== 'resources' || resources))
}

const KEY_STEP: Readonly<Record<string, (i: number, n: number) => number>> = {
  ArrowLeft: (i, n) => (i + n - 1) % n, ArrowRight: (i, n) => (i + 1) % n, Home: () => 0, End: (_i, n) => n - 1,
}

// APG tabs with roving tabindex; selection follows focus (ArrowLeft/Right wrap, Home/End jump).
function PageTabs({ ctx, visible, tab, onSelect }: { ctx: PluginContext; visible: readonly PageTabSpec[]; tab: PageTab; onSelect: (tab: PageTab) => void }) {
  const ids = visible.map(t => t.id)
  const refs = useRef<Record<string, HTMLButtonElement | null>>({})
  const onKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    const step = Object.hasOwn(KEY_STEP, e.key) ? KEY_STEP[e.key] : undefined
    const next = step === undefined ? undefined : ids[step(ids.indexOf(tab), ids.length)]
    if (next === undefined) return
    e.preventDefault()
    onSelect(next)
    try { refs.current[next]?.focus() } catch { /* focus is best-effort */ }
  }
  return <div className="fc2-tabs" role="tablist" aria-label="Factonio" onKeyDown={onKeyDown}>
    {visible.map(t => <button key={t.id} type="button" role="tab" id={`fc2-tab-${t.id}`} ref={(el: HTMLButtonElement | null) => { refs.current[t.id] = el }} data-tab={t.id} aria-selected={tab === t.id ? 'true' : 'false'} aria-controls={`fc2-panel-${t.id}`} tabIndex={tab === t.id ? 0 : -1} className="fc2-tab" onClick={() => onSelect(t.id)}>
      {t.label}
      {t.Badge === undefined ? null : <t.Badge key="badge" ctx={ctx} />}
    </button>)}
  </div>
}

/** The `/factonio` page shell: header, tabs and the active tab's panel (route state in `?tab=`). */
export function FactonioPage({ ctx }: { ctx: PluginContext }) {
  const route = useRoute()
  const visible = useVisibleTabs(ctx)
  const tab = resolveTab(route.tab, route.workstream, visible.map(t => t.id))
  const select = (next: PageTab) => navigatePage({ tab: next })
  const active = visible.find(t => t.id === tab)
  return <div className="fc2-page">
    <div className="fc2-wrap" data-tab={tab ?? undefined}>
      <header key="head" className="fc2-page-head">
        <h1 key="t" className="fc2-title">{'Factonio'}</h1>
        <p key="s" className="fc2-sub">{'Every chat and repository: act, audit, measure, tune.'}</p>
        {tab === null ? null : <PageTabs key="tabs" ctx={ctx} visible={visible} tab={tab} onSelect={select} />}
      </header>
      {active === undefined ? null : <section key={`panel-${active.id}`} className="fc2-panel" role="tabpanel" id={`fc2-panel-${active.id}`} aria-labelledby={`fc2-tab-${active.id}`} data-tab={active.id}>
          <active.Panel ctx={ctx} />
        </section>}
    </div>
  </div>
}
