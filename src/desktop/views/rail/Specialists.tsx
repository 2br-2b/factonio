// `Specialist reviews` in the open Unit: an independent disclosure between AI Verification and the Merge Gate, only
// while the served `specialist_review` is present. Its word follows the served review (`Blocked`, `Countersigned`),
// a running reviewer reads Running and advisory findings alone read amber; nothing unknown reads Passed. Reviewers are
// named by the served name and label (an advisory reviewer's red is softened to the amber diamond); briefs, digests,
// models and full findings stay in the Inspector, and the owner's countersign stays in the pinned stack.
import type { ReactNode } from 'react'
import type { Tone } from '../../components/Badge'
import { RunningGlyph, ToneGlyph } from '../../components/Cell'
import { plural } from '../../pure/formatters'
import type { CheckV2, SpecialistHistoryV2, SpecialistReviewV2, SpecialistReviewerV2 } from '../../types/api.generated'
import { History } from './StageHistory'
import type { HistRow } from './StageHistory'
import { Rows } from './StageRows'

export const SPECIALISTS = 'specialist_reviews'
export const SPECIALISTS_LABEL = 'Specialist reviews'

/** A reviewer's displayed tone: an advisory reviewer never renders red (it cannot hold the Unit). */
const toneOf = (r: SpecialistReviewerV2): Tone => (r.role !== 'required' && r.tone === 'bad' ? 'warn' : r.tone)
const green = (r: SpecialistReviewerV2) => toneOf(r) === 'ok'
const running = (r: SpecialistReviewerV2) => r.state === 'pending'

export interface SpecialistView { status: CheckV2['state']; word: string }

const SOFT: Readonly<Record<string, CheckV2['state']>> = { bad: 'fail', warn: 'warn' }

/** Reviewers that are not green outside a block: their actual findings counted (advisory ones alone read `advisory`),
 * else the served label of the first. */
function findingsWord(soft: readonly SpecialistReviewerV2[], fallback: string): string {
  const n = soft.reduce((sum, r) => sum + r.findings.length, 0)
  if (n === 0) return soft[0]?.label ?? fallback
  return soft.every(r => r.role !== 'required') ? plural(n, 'advisory finding', 'advisory findings') : plural(n, 'finding', 'findings')
}

/** The served review's own word: `Blocked` and `Countersigned` as served; unknown or empty never reads Passed. */
const SERVED: Readonly<Record<string, CheckV2['state']>> = { blocked: 'fail', countersigned: 'pass' }

/** The disclosure's state and word from the served review and its reviewers (counting findings, never voting). */
export function specialistView(review: SpecialistReviewV2): SpecialistView {
  const rs = review.reviewers
  if (rs.some(running)) return { status: 'running', word: 'Running' }
  const served = SERVED[review.state]
  if (served !== undefined) return { status: served, word: review.label }
  const soft = rs.filter(r => !green(r))
  if (soft.length > 0) return { status: 'warn', word: findingsWord(soft, review.label) }
  if (rs.length > 0 && (review.state === 'pass' || review.state === 'not_applicable')) return { status: 'pass', word: 'Passed' }
  return { status: SOFT[review.tone] ?? 'pending', word: review.label }
}

const Glyphs = ({ r }: { r: SpecialistReviewerV2 }) =>
  (running(r) ? <RunningGlyph /> : <ToneGlyph tone={toneOf(r)} />)

/** The first finding of a reviewer that did not pass (two lines at most) and how many more the Inspector holds. */
function Finding({ r }: { r: SpecialistReviewerV2 }) {
  const first = r.findings[0]
  if (green(r) || first === undefined) return null
  const more = r.findings.length - 1
  return <span className="fc2-ln-sub" data-finding="true">
    <span key="f" className="fc2-fnd">{first}</span>
    {more > 0 ? <span key="m">{`+ ${more} more in the Inspector`}</span> : null}
  </span>
}

function ReviewerRow({ r }: { r: SpecialistReviewerV2 }) {
  return <li className="fc2-ln" data-reviewer={r.id} data-role={r.role} data-state={r.state}>
    <Glyphs key="g" r={r} />
    <span key="n" className="fc2-ln-name">{r.name}</span>
    <span key="w" className="fc2-ln-word" data-tone={running(r) ? 'info' : toneOf(r)}>{r.label}</span>
    <Finding key="f" r={r} />
  </li>
}

/** Whether any reviewer is not green: what the closed disclosure still shows, whatever the review's own word. */
export const hasNonGreen = (review: SpecialistReviewV2) => review.reviewers.some(r => !green(r))

const ROLES = [['required', 'Required'], ['advisory', 'Advisory']] as const

/** Reviewers under `Required` and `Advisory` (`all`: every one, else only those not green); a blocking required group
 * says what it blocks: landing once the Change is published, publication before. */
export function SpecialistRows({ review, all, published }: { review: SpecialistReviewV2; all: boolean; published: boolean }) {
  const groups = ROLES.map(([role, label]) => {
    const mine = review.reviewers.filter(r => (role === 'required' ? r.role === 'required' : r.role !== 'required') && (all || !green(r)))
    if (mine.length === 0) return null
    const blocks = role === 'required' && review.state === 'blocked' && mine.some(r => !green(r) && !running(r))
    const head = blocks ? `${label} \u00b7 blocks ${published ? 'landing' : 'publication'}` : label
    return [<li key={`h/${role}`} className="fc2-ln-grp" data-tone={blocks ? 'bad' : undefined}>{head}</li>, ...mine.map(r => <ReviewerRow key={r.id} r={r} />)]
  }).filter(g => g !== null)
  if (groups.length === 0) return null
  return <Rows timed={false} label="Specialist reviewers">{groups.flat()}</Rows>
}

const WORST: readonly Tone[] = ['bad', 'warn', 'info', 'ok']

/** Earlier review rounds, oldest first by served round index: passed of rostered, and who did not pass. */
export function SpecialistHistory({ history }: { history: readonly SpecialistHistoryV2[] }) {
  const rounds = [...history].filter(h => h.reviewers.length > 0).sort((a, b) => (a.index ?? -Infinity) - (b.index ?? -Infinity))
  const rows: HistRow[] = rounds.map(h => {
    const bad = h.reviewers.filter(r => !green(r))
    const tone = WORST.find(t => h.reviewers.some(r => toneOf(r) === t)) ?? 'muted'
    const cells: ReactNode[] = [<span key="p" className="fc2-hc"><ToneGlyph tone={tone} />{`${h.reviewers.length - bad.length}/${h.reviewers.length}`}</span>,
      bad.length > 0 ? bad.map(r => r.name).join(', ') : '\u2014']
    return { key: h.id, index: h.index, cells }
  })
  return <History cols={[{ label: 'Passed' }, { label: 'Not passed', kind: 'names' }]} rows={rows} />
}
