import { useStatusQuery } from '../../api/live'
import { navigatePage, useRoute } from '../../api/routes'
import { CapabilityGate } from '../../components/Capability'
import { Seg } from '../../components/Seg'
import { PolicySection } from '../repos/PolicySection'
import { ReposList } from '../repos/ReposList'
import type { PageTabSpec, TabProps } from './tabSpec'

type Section = 'list' | 'policy'

const SECTIONS = [{ value: 'list', label: 'Repositories' }, { value: 'policy', label: 'Factory policy & Doctor' }] as const

/**
 * Settings (was "Repositories & policy"): `?section=list|policy`; the list's harness drawer is `?repo=<slug>&harness=1`.
 * The route is the only state: every change writes it and the tab re-renders from it.
 */
export function SettingsTab({ ctx }: TabProps) {
  const route = useRoute()
  const section: Section = route.section === 'policy' ? 'policy' : 'list'
  const drawer = route.harness ? route.repo : null
  const { status } = useStatusQuery(ctx)
  const go = (next: Section) => navigatePage({ tab: 'settings', section: next === 'policy' ? 'policy' : null })
  const openDrawer = (slug: string | null) => navigatePage(slug === null ? { tab: 'settings' } : { tab: 'settings', repo: slug, harness: '1' })
  return <div className="fc2-repos-tab" data-section={section}>
    <div key="nav" className="fc2-repos-nav">
      <Seg key="seg" label="Section" options={SECTIONS} value={section} onChange={v => go(v === 'policy' ? 'policy' : 'list')} />
      <p key="sub" className="fc2-sub">{section === 'list' ? 'Per-repository policy and harness trust.' : 'Global defaults, models, the Verification Panel, the watchdog and environment health in one place.'}</p>
    </div>
    {section === 'list'
      ? <CapabilityGate key="list" status={status} requires={['v2_repos']} surface="Repositories">
          {() => <ReposList ctx={ctx} drawer={drawer} onDrawer={openDrawer} onPolicy={() => go('policy')} />}
        </CapabilityGate>
      : <CapabilityGate key="policy" status={status} requires={['v2_policy']} surface="Factory policy & Doctor">
          {() => <PolicySection ctx={ctx} />}
        </CapabilityGate>}
  </div>
}

export const SETTINGS_TAB: PageTabSpec = { id: 'settings', label: 'Settings', shipped: true, Panel: SettingsTab }
