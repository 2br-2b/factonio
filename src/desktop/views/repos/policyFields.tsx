import type { ReactNode } from 'react'
import { Badge } from '../../components/Badge'
import type { PolicyDefaultsV2, PolicyFieldV2 } from '../../types/api.generated'

export type PolicyKey = keyof PolicyDefaultsV2

export interface PolicyFieldSpec {
  readonly key: PolicyKey
  readonly label: string
  /** The choices offered for a repository override; the PATCH route stays the only validator. */
  readonly options: readonly string[]
  /** A free whole-number input (`min` 1) instead of a closed list of options. */
  readonly numeric?: true
  /** Offers "Inherit" (PATCH `null`); the other fields are mandatory explicit per-repo values (`CLEARABLE_REPO_FIELDS`). */
  readonly clearable?: true
}

export const POLICY_FIELDS: readonly PolicyFieldSpec[] = [
  { key: 'merge_policy', label: 'Merge policy', options: ['ask', 'auto'] },
  { key: 'merge_method', label: 'Merge method', options: ['squash', 'merge', 'rebase'], clearable: true },
  { key: 'publish_policy', label: 'Publish policy', options: ['ask', 'auto'] },
  { key: 'max_retries', label: 'Max retries', options: [], numeric: true },
  { key: 'gate_verify_on_ci', label: 'CI pre-gate', options: ['auto', 'always', 'never'], clearable: true },
  { key: 'overlap_rebase_policy', label: 'Overlap-rebase policy', options: ['strict', 'conflicts_only'], clearable: true },
  { key: 'default_rigor', label: 'Rigor', options: ['standard', 'high'], clearable: true },
  { key: 'design_provider', label: 'Design provider', options: ['hermes', 'claude-design', 'off'], clearable: true },
  { key: 'design_approval', label: 'Design approval', options: ['ask', 'auto'], clearable: true },
  { key: 'o11y_check', label: 'O11y Tracing', options: ['off', 'on'] },
  { key: 'flag_audit', label: 'Feature Flags', options: ['off', 'on'] },
]

/** Each field spec with its served value; a field an older backend does not serve is omitted, never defaulted. */
export function servedPolicyFields(fields: Partial<Record<PolicyKey, PolicyFieldV2>>): [PolicyFieldSpec, PolicyFieldV2][] {
  const served: [PolicyFieldSpec, PolicyFieldV2][] = []
  for (const spec of POLICY_FIELDS) {
    const field = fields[spec.key]
    if (field !== undefined) served.push([spec, field])
  }
  return served
}

export const fmtPolicyValue = (v: string | number | null): string => (v === null ? '—' : String(v))

/** Where a value comes from, at the repository level (`repo`) or the factory level (`global`). */
type Level = 'repo' | 'global'

const SOURCE_TEXT: Readonly<Record<Level, Readonly<Record<string, string>>>> = {
  repo: { repo: 'set here', global: 'inherited from global', default: 'inherited from default' },
  global: { global: 'set globally', default: 'built-in default' },
}

/** The served effective value plus its source; an invalid stored value fails closed with a warning. */
export function PolicyValue({ field, level }: { field: PolicyFieldV2; level: Level }) {
  if (field.source === 'invalid') {
    return <span className="fc2-pol-v" data-source="invalid">
      <Badge tone="warn">{`Invalid value · using ${fmtPolicyValue(field.effective)}`}</Badge>
    </span>
  }
  return <span className="fc2-pol-v" data-source={field.source}>
    <span key="v" className="fc2-pol-eff">{fmtPolicyValue(field.effective)}</span>
    <span key="s" className="fc2-pol-src">{SOURCE_TEXT[level][field.source] ?? field.source}</span>
  </span>
}

/** A `<dl>` of every policy field `fields` serves. */
export function PolicyList({ fields, level }: { fields: PolicyDefaultsV2; level: Level }) {
  return <dl className="fc2-pol">
    {servedPolicyFields(fields).map(([f, field]) => <div key={f.key} className="fc2-pol-item" data-field={f.key}>
      <dt key="t">{f.label}</dt>
      <dd key="d"><PolicyValue field={field} level={level} /></dd>
    </div>)}
  </dl>
}

/** One titled policy card; `aside` sits beside the title (a badge or a button). */
export function Section({ id, title, aside, children }: { id: string; title: string; aside?: ReactNode; children: ReactNode }) {
  return <section className="fc2-card" aria-labelledby={id} data-section={id}>
    <div key="h" className="fc2-card-head">
      <h3 key="t" id={id} className="fc2-card-t">{title}</h3>
      {aside}
    </div>
    {children}
  </section>
}
