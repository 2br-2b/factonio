import type { PluginContext } from '@hermes/plugin-sdk'
import type { MouseEvent, ReactNode } from 'react'
import { useV2Query } from '../../api/live'
import { host, useQueryClient } from '../../api/runtime'
import { getPolicy, v2Key } from '../../api/v2'
import { Badge } from '../../components/Badge'
import { CopyCommand } from '../../components/CopyCommand'
import { Disclosure } from '../../components/Disclosure'
import { Glyph } from '../../components/Glyph'
import { KeyValue } from '../../components/KeyValue'
import { ScreenState } from '../../components/ScreenState'
import { DEFAULT_AUX_MODEL_ROUTE, plural } from '../../pure/formatters'
import type { DoctorSummaryV2, ModelFieldV2, OtlpEndpointV2, PolicyResponse, TelemetryPolicyV2, VerifyPanelV2, WatchdogPolicyV2 } from '../../types/api.generated'
import { PolicyList, PolicyValue, Section } from './policyFields'
import { ResourcesSection } from './ResourcesSection'

export const POLICY_KEY = v2Key('policy')

const LEVEL_LABEL: Readonly<Record<string, string>> = { repo: 'Repository', global: 'Factory policy', default: 'Built-in default' }

/** "Precedence: Repository → Factory policy → Built-in default", in the served order. */
export const precedenceLine = (levels: readonly string[]) => `Precedence: ${levels.map(l => LEVEL_LABEL[l] ?? l).join(' → ')}`

function PhaseModels({ models }: { models: Readonly<Record<string, ModelFieldV2>> }) {
  const rows = Object.entries(models)
  if (rows.length === 0) return <p className="fc2-help">{'No phase models are reported.'}</p>
  return <table className="fc2-tbl">
    <thead key="h"><tr><th key="p" scope="col">{'Phase'}</th><th key="m" scope="col">{'Model'}</th><th key="e" scope="col">{'Effort'}</th><th key="v" scope="col">{'Vendor'}</th><th key="s" scope="col">{'Short name'}</th></tr></thead>
    <tbody key="b">
      {rows.map(([phase, m]) => <tr key={phase} data-phase={phase}>
        <th key="p" scope="row">{phase}</th>
        <td key="m"><code className="fc2-mono">{m.effective ?? 'Not configured'}</code></td>
        <td key="e">{m.reasoning_effort_source === 'invalid' ? 'Invalid' : m.reasoning_effort ?? '—'}</td>
        <td key="v">{m.vendor ?? '—'}</td>
        <td key="s">{m.model_short ?? '—'}</td>
      </tr>)}
    </tbody>
  </table>
}

function VerifyPanel({ panel }: { panel: VerifyPanelV2 }) {
  return <div className="fc2-vp" data-valid={panel.valid ? 'true' : 'false'}>
    {panel.warning === null ? null : <p key="w" className="fc2-note" data-tone="warn"><Glyph kind="dia" />{` ${panel.warning}`}</p>}
    {panel.advisories.length === 0 ? null : <ul key="a" className="fc2-vp-adv">{panel.advisories.map(a => <li key={a}>{a}</li>)}</ul>}
    {panel.members.length === 0
      ? <p key="m" className="fc2-help">{'No panel members are configured.'}</p>
      : <ul key="m" className="fc2-vp-members">{panel.members.map((m, i) => <li key={`${i}:${m.label}`} data-vendor={m.vendor ?? ''}>
          <code key="l" className="fc2-mono">{m.label}</code>
          <span key="v" className="fc2-help">{[m.vendor ?? 'unknown vendor', m.model_short, m.reasoning_effort ? `effort ${m.reasoning_effort}` : null].filter(Boolean).join(' · ')}</span>
        </li>)}</ul>}
  </div>
}

const watchdogRows = (w: WatchdogPolicyV2): [string, string][] => [
  ['Check interval', plural(w.interval_minutes, 'minute', 'minutes')],
  ['Stale heartbeat', plural(w.stale_heartbeat_minutes, 'minute', 'minutes')],
  ['First progress within', plural(w.initial_progress_minutes, 'minute', 'minutes')],
]

/** Failing checks first, the warnings count, healthy checks folded; "Re-check" refetches `GET /v2/policy`. */
function Doctor({ doctor, onRecheck }: { doctor: DoctorSummaryV2; onRecheck: () => void }) {
  const healthy = doctor.checks.filter(c => c.ok)
  const aside = <button key="r" type="button" className="fc2-btn fc2-btn--sm" data-action="recheck-doctor" onClick={onRecheck}>{'Re-check'}</button>
  return <Section id="fc2-doctor-h" title="Doctor" aside={aside}>
    <p key="tally" className="fc2-doc-tally">
      {doctor.ok ? <Badge key="s" tone="ok">{'Healthy'}</Badge> : <Badge key="s" tone="bad">{`${doctor.failing.length} failing`}</Badge>}
      <span key="w" className="fc2-help">{plural(doctor.warnings_count, 'warning', 'warnings')}</span>
    </p>
    {doctor.failing.length === 0 ? null : <ul key="f" className="fc2-doc" aria-label="Failing checks">
        {doctor.failing.map(name => <li key={name} data-ok="false"><span key="g" className="fc2-tone" data-tone="bad"><Glyph kind="x" label="Failing" /></span><span key="n">{name}</span></li>)}
      </ul>}
    <Disclosure key="ok" id="fc2-doctor-ok" summary={plural(healthy.length, 'healthy check', 'healthy checks')}>
      <ul className="fc2-doc">{healthy.map(c => <li key={c.name} data-ok="true"><span key="g" className="fc2-tone" data-tone="ok"><Glyph kind="dot" label="Healthy" /></span><span key="n">{c.name}</span></li>)}</ul>
    </Disclosure>
  </Section>
}

const FILE_SINK_LABEL: Readonly<Record<string, string>> = { default: 'Default location', custom: 'Custom path' }

function OtlpEndpoint({ endpoint }: { endpoint: OtlpEndpointV2 }) {
  if (endpoint.source === 'invalid') return <Badge tone="warn">{'Invalid value · HTTP export disabled'}</Badge>
  if (endpoint.value === null) return <span className="fc2-help">{'Not set'}</span>
  return <code className="fc2-mono">{endpoint.value}</code>
}

const fileSink = (source: string): ReactNode =>
  source === 'invalid' ? <Badge tone="warn">{'Invalid path · file export disabled'}</Badge> : FILE_SINK_LABEL[source] ?? source

function telemetryRows(t: TelemetryPolicyV2): [string, ReactNode][] {
  const traces: [string, ReactNode][] = t.otlp_endpoint.effective === null ? [] : [['Traces URL', <code key="u" className="fc2-mono">{t.otlp_endpoint.effective}</code>]]
  return [
    ['Export mode', <PolicyValue key="m" field={t.otlp_export} level="global" />],
    ['Collector endpoint', <OtlpEndpoint key="e" endpoint={t.otlp_endpoint} />],
    ...traces,
    ['Trace file', fileSink(t.file_sink)],
    ['Active sinks', t.sinks.length === 0 ? 'None' : t.sinks.join(' + ')],
    ['Auth headers', `${plural(t.auth_headers_configured, 'header', 'headers')} configured`],
  ]
}

/** "Trace export (OTLP)": served, fail-closed settings only; absent on an older backend that omits ``telemetry``. */
function TraceExport({ ctx, telemetry }: { ctx: PluginContext; telemetry: TelemetryPolicyV2 | undefined }) {
  if (telemetry === undefined) return null
  return <Section id="fc2-pt-h" title="Trace export (OTLP)">
    <KeyValue key="kv" rows={telemetryRows(telemetry)} />
    {telemetry.warnings.map(w => <p key={`w:${w}`} className="fc2-note" data-tone="warn"><Glyph kind="dia" />{` ${w}`}</p>)}
    <p key="note" className="fc2-help" data-note="headers">{`Read-only here. Auth headers come only from ${telemetry.auth_header_env.join(' / ')}; their values are never shown.`}</p>
    <CopyCommand key="cmd" ctx={ctx} command="hermes factonio telemetry" />
  </Section>
}

function openAgentSettings(e: MouseEvent<HTMLAnchorElement>) {
  e.preventDefault()
  host.navigate(DEFAULT_AUX_MODEL_ROUTE)
}

function PolicyView({ ctx, data, onRecheck }: { ctx: PluginContext; data: PolicyResponse; onRecheck: () => void }) {
  const panelBadge = data.verify_panel.valid ? <Badge key="b" tone="ok">{'Ready'}</Badge> : <Badge key="b" tone="warn">{'Needs attention'}</Badge>
  return [
    <div key="lead" className="fc2-policy-lead">
      <p key="p" className="fc2-sub">{`Read-only here. ${precedenceLine(data.precedence)}.`}</p>
      <a key="a" className="fc2-btn fc2-btn--sm" href={DEFAULT_AUX_MODEL_ROUTE} data-action="open-agent-settings" onClick={openAgentSettings}>{'Edit in Agent settings'}</a>
    </div>,
    <Section key="defaults" id="fc2-pg-h" title="Global defaults"><PolicyList fields={data.defaults} level="global" /></Section>,
    <Section key="models" id="fc2-pm-h" title="Phase models"><PhaseModels models={data.phase_models} /></Section>,
    <Section key="panel" id="fc2-pv-h" title="Verification Panel" aside={panelBadge}><VerifyPanel panel={data.verify_panel} /></Section>,
    <Section key="watchdog" id="fc2-pw-h" title="Watchdog"><KeyValue rows={watchdogRows(data.watchdog)} /></Section>,
    <TraceExport key="telemetry" ctx={ctx} telemetry={data.telemetry} />,
    <ResourcesSection key="resources" ctx={ctx} resources={data.resources} />,
    <Doctor key="doctor" doctor={data.doctor} onRecheck={onRecheck} />,
  ]
}

/** "Factory policy & Doctor" (`GET /v2/policy`): read-only; edits happen in the host Agent settings. */
export function PolicySection({ ctx }: { ctx: PluginContext }) {
  const client = useQueryClient()
  const { query, paused } = useV2Query<PolicyResponse>(ctx, { queryKey: POLICY_KEY, queryFn: () => getPolicy(ctx) })
  const recheck = () => { client.invalidateQueries({ queryKey: POLICY_KEY }).catch(() => undefined) }
  return <div className="fc2-policy">
    <ScreenState query={query} paused={paused}>{data => <PolicyView ctx={ctx} data={data} onRecheck={recheck} />}</ScreenState>
  </div>
}
