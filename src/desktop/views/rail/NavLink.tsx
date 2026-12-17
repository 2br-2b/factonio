import type { MouseEvent, ReactNode } from 'react'
import { pageHref } from '../../api/routes'
import { host } from '../../api/runtime'
import { plural } from '../../pure/formatters'

/** `↗`: the one in-app navigation glyph (the link changes the main canvas). */
const ARROW = <span className="fc2-nav-arrow" aria-hidden="true">{'\u2197'}</span>

/** An in-app link: a real `href` for the URL scheme, followed through `host.navigate` (then `onNavigate`). */
export function NavLink({ href, className = 'fc2-nav-link', arrow = true, label, current = false, onNavigate, children }: {
  href: string; className?: string; arrow?: boolean; label?: string; current?: boolean; onNavigate?: () => void; children: ReactNode
}) {
  const go = (e: MouseEvent) => {
    e.preventDefault()
    host.navigate(href)
    onNavigate?.()
  }
  return <a className={className} href={href} aria-label={label} title={label} aria-current={current ? 'page' : undefined} onClick={go}>
    {children}
    {arrow ? ARROW : null}
  </a>
}

/** The 11×11 open-in-box NE arrow of a dashboard icon (distinct from the `#PR ↗` forge text). */
const OPEN_IN_BOX = <svg className="fc2-dash-svg" viewBox="0 0 12 12" aria-hidden="true" focusable="false">
  <path key="b" d="M5 2.5H2.8A1.3 1.3 0 0 0 1.5 3.8v5.4a1.3 1.3 0 0 0 1.3 1.3h5.4a1.3 1.3 0 0 0 1.3-1.3V7" />
  <path key="h" d="M7 1.5h3.5V5" />
  <path key="a" d="M5.5 6.5 10.5 1.5" />
</svg>

/** A 24×24 open-in-dashboard icon link: `label` is its accessible name and native tooltip. A sibling of any toggle,
 * so following it never opens or closes a disclosure. */
export function DashLink({ href, label, current = false }: { href: string; label: string; current?: boolean }) {
  const go = (e: MouseEvent) => {
    e.preventDefault()
    e.stopPropagation()
    host.navigate(href)
  }
  return <a className="fc2-dash-ic" data-action="open-dashboard" href={href} aria-label={label} title={label} aria-current={current ? 'page' : undefined} onClick={go}>
    {OPEN_IN_BOX}
  </a>
}

/** The quiet "N audit findings ↗" link to Ledger → Flagged (scoped to `workstream` when given); nothing at zero. */
export function AuditLink({ count, workstream = null }: { count: number | undefined; workstream?: string | null }) {
  if (count === undefined || count <= 0) return null
  return <NavLink href={pageHref({ tab: 'ledger', preset: 'flagged', workstream })} className="fc2-nav-link fc2-audit-link">
    {plural(count, 'audit finding', 'audit findings')}
  </NavLink>
}
