// The Unit Inspector's `Specialist reviews` section (`UnitDetailV2.specialist_review`): the served state, sentence,
// round / head / required revision, one row per reviewer (served label and tone, Verdict, model, reason, findings, next
// action, Details), the countersign record, the served actions (countersign, revoke) and earlier rounds. It is kept
// apart from Code Check, Behavior Check and the Verification Panel, and decides nothing: every word is served.
import type { PluginContext } from '@hermes/plugin-sdk'
import { useFocusWhen } from '../../api/host'
import { Badge } from '../../components/Badge'
import { ToneGlyph } from '../../components/Cell'
import { Disclosure } from '../../components/Disclosure'
import { Glyph } from '../../components/Glyph'
import { KeyValue } from '../../components/KeyValue'
import { shortSha } from '../../pure/formatters'
import type { SpecialistHistoryV2, SpecialistReviewV2, SpecialistReviewerV2 } from '../../types/api.generated'
import { VendorChip } from './Rounds'
import { Actions } from './StagePanels'

export const SECTION_ID = 'fc2-sr'
const NOTE = 'separate from Code Check, Behavior Check and the Verification Panel'

const mono = (v: string | null) => (v === null ? 'None' : <code className="fc2-mono" title={v}>{shortSha(v)}</code>)

/** The served status word with its tone; a running reviewer shows the stock spinner (the word already names it). */
function Status({ r }: { r: SpecialistReviewerV2 }) {
  return <span className="fc2-card-status fc2-tone" data-tone={r.tone}>
    {r.state === 'pending' ? <Glyph key="g" kind="spin" label={null} /> : <ToneGlyph key="g" tone={r.tone} />}
    <span key="t">{r.label}</span>
  </span>
}

function Details({ idBase, r }: { idBase: string; r: SpecialistReviewerV2 }) {
  return <Disclosure id={`${idBase}-details`} summary={<span className="fc2-help">{'Details'}</span>}>
    <KeyValue rows={[['ID', <code key="id" className="fc2-mono">{r.id}</code>], ['Card', r.card_id === null ? 'None' : <code key="c" className="fc2-mono">{r.card_id}</code>],
      ['Head', mono(r.head_sha)], ['Brief digest', mono(r.brief_sha256)]]} />
  </Disclosure>
}

/** One reviewer: status, name, role, Verdict (when it says more than the status) and model; then its served text. */
function ReviewerResult({ idBase, r }: { idBase: string; r: SpecialistReviewerV2 }) {
  return <li className="fc2-sr" data-reviewer={r.id} data-state={r.state} data-role={r.role}>
    <div key="h" className="fc2-card">
      <Status key="s" r={r} />
      <span key="n" className="fc2-card-title">{r.name}</span>
      <span key="r" className="fc2-help">{r.role}</span>
      {r.verdict !== null && r.verdict !== r.state ? <span key="v" className="fc2-chip" data-chip="verdict">{r.verdict}</span> : null}
      <VendorChip key="m" vendor={r.model?.provider ?? null} model={r.model?.model ?? null} />
    </div>
    <div key="b" className="fc2-sr-body">
      {r.reason === null ? null : <p key="r" className="fc2-sr-reason">{r.reason}</p>}
      {r.findings.length === 0 ? null : <ul key="f" className="fc2-sr-findings" aria-label={`Findings of ${r.name}`}>{r.findings.map((f, i) => <li key={String(i)}>{f}</li>)}</ul>}
      {r.action === null ? null : <p key="a" className="fc2-sr-next">{r.action}</p>}
      <Details key="d" idBase={`${idBase}-${r.id}`} r={r} />
    </div>
  </li>
}

const ReviewerResults = ({ idBase, rows }: { idBase: string; rows: readonly SpecialistReviewerV2[] }) =>
  <ul className="fc2-sr-list">{rows.map(r => <ReviewerResult key={r.id} idBase={idBase} r={r} />)}</ul>

/** `Round N · head … · required revision …`; with no round, `No round` and no head. */
function Facts({ review }: { review: SpecialistReviewV2 }) {
  const round = review.round
  const facts = round === null
    ? ['No round']
    : [round.index === null ? 'Round' : `Round ${round.index}`, ...(round.head_sha === null ? [] : [`head ${shortSha(round.head_sha)}`])]
  if (review.policy_revision !== null) facts.push(`required revision ${shortSha(review.policy_revision)}`)
  return <p className="fc2-facts">{facts.map(f => <span key={f}>{f}</span>)}</p>
}

/** An earlier round, under the round and head it reviewed (a late result never joins the current rows). */
function EarlierRound({ past, current }: { past: SpecialistHistoryV2; current: string | null }) {
  const head = past.head_sha === null ? 'unknown head' : `head ${shortSha(past.head_sha)}`
  const moved = past.head_sha !== current ? ' · not the current head' : ''
  return <div className="fc2-sr-round" data-round={past.id}>
    <h4 key="h" className="fc2-stage-sub">{`Earlier round${past.index === null ? '' : ` ${past.index}`} · ${head}${moved}`}</h4>
    <ReviewerResults key="l" idBase={`fc2-sr-${past.id}`} rows={past.reviewers} />
  </div>
}

/** The section; `focus` (a changing truthy value) scrolls to and focuses it (`Go to Specialist reviews`), as does
 * `routed` turning true (a sidebar link to `?section=specialist_reviews`, once the section mounts). */
export function SpecialistReviews({ ctx, review, focus, routed = false }: { ctx: PluginContext; review: SpecialistReviewV2; focus: unknown; routed?: boolean }) {
  const ref = useFocusWhen<HTMLElement>(focus, routed)
  return <section ref={ref} id={SECTION_ID} className="fc2-sec" aria-labelledby="fc2-sr-h" data-section="specialist-reviews" data-state={review.state} tabIndex={-1}>
    <div key="h" className="fc2-sec-head">
      <h3 key="t" id="fc2-sr-h">{'Specialist reviews'}</h3>
      <span key="n" className="fc2-sec-note">{NOTE}</span>
    </div>
    <p key="s" className="fc2-sr-state"><Badge key="b" tone={review.tone} size="md">{review.label}</Badge><span key="r" className="fc2-sr-why">{review.reason}</span></p>
    <Facts key="f" review={review} />
    {review.reviewers.length === 0 ? null : <ReviewerResults key="l" idBase="fc2-sr-current" rows={review.reviewers} />}
    {review.countersign_id === null ? null : <p key="cs" className="fc2-note" data-countersign={review.countersign_id}>{`Countersigned by the owner · record ${review.countersign_id}`}</p>}
    {review.actions.length === 0 ? null : <div key="a" className="fc2-sr-acts"><Actions ctx={ctx} actions={review.actions} emphasis={review.countersignable} /></div>}
    {review.history.map(h => <EarlierRound key={h.id} past={h} current={review.round?.head_sha ?? review.head_sha} />)}
  </section>
}
