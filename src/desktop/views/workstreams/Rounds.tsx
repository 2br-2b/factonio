// Build rounds and their cards: vendor chips and live / final timers from the served `active_seconds` +
// `anchor_epoch_ms` (live = active + now − anchor, ticking on the shared 1 s card clock).
import { useCardClock } from '../../api/clock'
import { Badge } from '../../components/Badge'
import { fmtDur, plural } from '../../pure/formatters'
import type { CardV2, RoundV2 } from '../../types/api.generated'

/** The anchor a timer may tick from: only a served running card's; any other status ignores a stale anchor. */
export const liveAnchor = (running: boolean, anchor: number | null): number | null => (running ? anchor : null)

/** A card's active time: live from `anchor_epoch_ms` only while `running`, else fixed at `active_seconds`. */
export function CardTime({ active, anchor, running }: { active: number | null; anchor: number | null; running: boolean }) {
  const ticking = liveAnchor(running, anchor)
  const now = useCardClock(ticking !== null)
  if (active === null && ticking === null) return null
  const live = ticking === null ? 0 : Math.max(0, (now - ticking) / 1000)
  return <span className="fc2-timer" data-live={ticking === null ? 'false' : 'true'}>{fmtDur((active ?? 0) + live)}</span>
}

const named = (s: string | null): s is string => typeof s === 'string' && s !== ''

/** `vendor · model` as one chip (the vendor half in its own span, so a narrow sidebar can fold it; `title` keeps the
 * full text); nothing when the server names neither. */
export function VendorChip({ vendor, model }: { vendor: string | null; model: string | null }) {
  const text = [vendor, model].filter(named).join(' · ')
  if (text === '') return null
  return <span className="fc2-chip" data-chip="vendor" title={text}>
    {named(vendor) && named(model) ? [<span key="v" className="fc2-chip-vendor">{`${vendor} · `}</span>, model] : text}
  </span>
}

/** One card: served status, title, vendor chip, verdict and its timer. */
export function CardRow({ card }: { card: CardV2 }) {
  return <li className="fc2-card" data-id={card.id} data-status={card.status} data-phase={card.phase ?? undefined}>
    <span key="s" className="fc2-card-status">{card.status}</span>
    <span key="t" className="fc2-card-title">{card.title}</span>
    <VendorChip key="v" vendor={card.vendor} model={card.model_short} />
    {card.verdict ? <span key="vd" className="fc2-chip" data-chip="verdict">{card.verdict}</span> : null}
    <CardTime key="time" active={card.active_seconds} anchor={card.anchor_epoch_ms} running={card.status === 'running'} />
  </li>
}

function RoundHead({ round }: { round: RoundV2 }) {
  return <div className="fc2-round-head">
    <span key="n" className="fc2-round-name">{`Round ${round.index}`}</span>
    {round.duration_seconds === null ? null : <span key="d" className="fc2-help">{fmtDur(round.duration_seconds)}</span>}
    {Object.entries(round.verdicts).map(([phase, verdict]) => <Badge key={phase} tone="muted">{`${phase}: ${verdict}`}</Badge>)}
  </div>
}

/** Rounds oldest → newest (served order), each with the cards `keep` selects. */
export function RoundList({ rounds, keep = () => true }: { rounds: readonly RoundV2[]; keep?: (card: CardV2) => boolean }) {
  return <ol className="fc2-rounds">
    {rounds.map(r => <li key={String(r.index)} className="fc2-round" data-round={String(r.index)}>
      <RoundHead key="h" round={r} />
      <ul key="c" className="fc2-cards">{r.cards.filter(keep).map(c => <CardRow key={c.id} card={c} />)}</ul>
    </li>)}
  </ol>
}

/** Every round of the unit, oldest to newest. */
export function RoundsHistory({ rounds }: { rounds: readonly RoundV2[] }) {
  return <section className="fc2-sec" aria-labelledby="fc2-hist-h" data-section="history">
    <div key="h" className="fc2-sec-head">
      <h3 key="t" id="fc2-hist-h">{'History'}</h3>
      <span key="m" className="fc2-sec-note">{`${plural(rounds.length, 'round', 'rounds')}, oldest to newest`}</span>
    </div>
    {rounds.length > 0 ? <RoundList key="r" rounds={rounds} /> : <p key="r" className="fc2-help">{'No cards yet. Cards appear when Build starts.'}</p>}
  </section>
}
