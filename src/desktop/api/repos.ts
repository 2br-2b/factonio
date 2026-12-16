// The explicit repository owner controls outside `ActionV2`: the repo policy editor's and the Specialist reviewers
// drawer's `PATCH /repos/{slug}`, and the harness drawer's "Run audit" (`POST /repos/{slug}/harness/audit`).
import type { PluginContext } from '@hermes/plugin-sdk'

type Rest = Pick<PluginContext, 'rest'>

/** One PATCH value: an option code, a whole number, or `null` (inherit: clear the repository override). */
export type RepoPatchValue = string | number | null

/** The fields of a `harness_audit` run the drawer reads; the server adds more. */
export interface HarnessAuditResult {
  readonly ok?: boolean
  readonly drifted?: boolean
}

const seg = (s: string) => encodeURIComponent(s)

/** `PATCH /repos/{slug}` with only `fields` plus the explicit human confirmation the route requires. */
export const patchRepo = (ctx: Rest, slug: string, fields: Readonly<Record<string, RepoPatchValue>>) =>
  ctx.rest<unknown>(`/repos/${seg(slug)}`, { method: 'PATCH', body: { ...fields, confirmed: true } })

/** The fields of a saved specialist reviewer policy the drawer reads; the server adds more. */
export interface SpecialistPolicySaved {
  readonly changed?: boolean
  readonly old_required_policy_revision?: string | null
  readonly required_policy_revision?: string | null
}

/** `PATCH /repos/{slug}` with the full reviewer list, the `policy_digest` it was edited from and the confirmation. */
export const patchSpecialistReviewers = (ctx: Rest, slug: string, reviewers: readonly unknown[], digest: string | null) =>
  ctx.rest<SpecialistPolicySaved>(`/repos/${seg(slug)}`, { method: 'PATCH', body: { specialist_reviewers: reviewers, expected_specialist_policy_digest: digest, confirmed: true } })

/** `POST /repos/{slug}/harness/audit`: a read-only drift audit that records one `harness_audit` Ledger row. */
export const postHarnessAudit = (ctx: Rest, slug: string) =>
  ctx.rest<HarnessAuditResult>(`/repos/${seg(slug)}/harness/audit`, { method: 'POST', body: {} })
