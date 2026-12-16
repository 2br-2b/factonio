// The rail's workstream `Decisions` disclosure, closed by default (nothing is read until it opens): a workstream's
// newest human Ledger rows (`GET /v2/trail?workstream=&preset=human&limit=5`) with `All in Ledger ↗`. The Inspector's
// unit Decisions read the server unit filter (`&unit=`), newest first, keyset-paged with `Show more`.
import type { PluginContext } from '@hermes/plugin-sdk'
import type { ReactNode } from 'react'
import { useStatusQuery, useV2Query } from '../../api/live'
import { pageHref } from '../../api/routes'
import { getTrail, v2Key } from '../../api/v2'
import type { TrailQuery } from '../../api/v2'
import { Badge } from '../../components/Badge'
import { CapabilityGate } from '../../components/Capability'
import { Disclosure } from '../../components/Disclosure'
import { ScreenState } from '../../components/ScreenState'
import { fmtAgo } from '../../pure/formatters'
import type { LedgerItem, LedgerResponse } from '../../types/api.generated'
import { useOlderPages } from '../workstreams/data'
import { NavLink } from './NavLink'

/** Rows per read of the rail's Decisions (a workstream shows only its newest page). */
export const DECISIONS_PAGE = 5

const trailQuery = (workstream: string, unit?: string, before?: string, limit = DECISIONS_PAGE): TrailQuery =>
  ({ workstream, ...(unit === undefined ? {} : { unit }), preset: 'human', limit, ...(before === undefined ? {} : { before }) })

const Row = ({ d }: { d: LedgerItem }) => <li className="fc2-decision" data-id={d.id}>
  <span key="l" className="fc2-decision-label">{d.label}</span>
  <Badge key="r" tone={d.result_tone}>{d.result_label}</Badge>
  <span key="m" className="fc2-help">{`${d.actor} · ${fmtAgo(d.ts)}`}</span>
  {d.why ? <span key="y" className="fc2-decision-why">{d.why}</span> : null}
</li>

const List = ({ rows }: { rows: readonly LedgerItem[] }) => <ul className="fc2-decisions">{rows.map(d => <Row key={d.id} d={d} />)}</ul>

interface Props { ctx: PluginContext; workstream: string }

/** One unit's human decisions from the server unit filter, newest first, `limit` rows per keyset page (`Show more`). */
export function UnitDecisionPages({ ctx, workstream, unitKey, limit = DECISIONS_PAGE }: Props & { unitKey: string; limit?: number }) {
  const { query, paused } = useV2Query<LedgerResponse>(ctx, {
    queryKey: v2Key('trail', 'unit', workstream, unitKey, limit),
    queryFn: () => getTrail(ctx, trailQuery(workstream, unitKey, undefined, limit)),
  })
  const more = useOlderPages(`${workstream}\u0000${unitKey}`, query.data, before => getTrail(ctx, trailQuery(workstream, unitKey, before, limit)))
  return <ScreenState query={query} paused={paused} isEmpty={d => d.items.length === 0} empty="No one has had to decide anything on this unit.">
    {() => <>
      <List key="l" rows={more.pages.flatMap(p => p.items)} />
      {more.canLoad
        ? <button key="more" type="button" className="fc2-link" data-action="more-decisions" disabled={more.busy} aria-busy={more.busy ? 'true' : 'false'} onClick={() => { void more.load() }}>{'Show more'}</button>
        : null}
      {more.error ? <p key="e" className="fc2-err" role="alert">{more.error}</p> : null}
    </>}
  </ScreenState>
}

function NewestFive({ ctx, workstream }: Props) {
  const { query, paused } = useV2Query<LedgerResponse>(ctx, {
    queryKey: v2Key('trail', 'workstream', workstream),
    queryFn: () => getTrail(ctx, trailQuery(workstream)),
  })
  return [
    <ScreenState key="s" query={query} paused={paused} isEmpty={d => d.items.length === 0} empty="No one has had to decide anything in this workstream yet.">
      {d => <List rows={d.items.slice(0, DECISIONS_PAGE)} />}
    </ScreenState>,
    <NavLink key="l" href={pageHref({ tab: 'ledger', workstream })}>{'All in Ledger'}</NavLink>,
  ]
}

function Gated({ ctx, surface, children }: { ctx: PluginContext; surface: string; children: () => ReactNode }) {
  const { status } = useStatusQuery(ctx)
  return <CapabilityGate status={status} requires={['v2_trail']} surface={surface}>{children}</CapabilityGate>
}

/** `Decisions · N` with a served count, else `Decisions`. */
const decisionsSummary = (count: unknown): string => (typeof count === 'number' && Number.isFinite(count) ? `Decisions · ${count}` : 'Decisions')

/** A workstream card's foot, `Decisions` (`· N`: its served `human_decision_count`): its newest five human Ledger rows
 * and `All in Ledger ↗`, scoped to the workstream. A served zero has none; an unknown count keeps `Decisions`. */
export function WorkstreamDecisions({ id, count, ...p }: Props & { id: string; count: number | null | undefined }) {
  if (count === 0) return null
  return <div className="fc2-rws-dec" data-note="decisions">
    <Disclosure id={id} summary={decisionsSummary(count)}><Gated ctx={p.ctx} surface="Workstream decisions">{() => <NewestFive {...p} />}</Gated></Disclosure>
  </div>
}
