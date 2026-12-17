// Earlier rounds of an opened stage, oldest first: one hairline, then one compact row per round (the three newest
// rounds with evidence for that stage; older ones are counted above, where they belong in the order). One governing
// glyph and neutral word per cell, from served round indices, verdicts and receipts; an unavailable result is `—`.
// A past round's own reruns stay in the Inspector.
import type { ReactNode } from 'react'
import { ToneGlyph } from '../../components/Cell'
import { StateGlyph } from '../../components/Spine'
import { fmtDur, plural } from '../../pure/formatters'
import type { CardV2, MechanicalRunV2, RoundV2, UnitDetailV2 } from '../../types/api.generated'
import { EarlierGlyph, cardLane, isBuild, isVerify, laneWord, phaseName, phaseOrder, verdictLabel, verdictTone } from './SpineLanes'
import type { Tax } from './SpineLanes'
import { harnessRunState, stateWord } from './StageRows'

const ROUNDS_MAX = 3
const DASH = '\u2014'

interface Col { label: string; kind?: 'time' | 'names' }
export interface HistRow { key: string; index: number | null; cells: readonly ReactNode[] }

const Cell = ({ glyph, word }: { glyph: ReactNode; word: string }) => <span className="fc2-hc">{glyph}{word}</span>
const secs = (s: number | null | undefined) => (typeof s === 'number' && Number.isFinite(s) ? fmtDur(s) : DASH)

/** The table of `rows` (oldest first): the newest three, with `N earlier rounds in the Inspector` above them. */
export function History({ cols, rows }: { cols: readonly Col[]; rows: readonly HistRow[] }) {
  if (rows.length === 0) return null
  const shown = rows.slice(-ROUNDS_MAX)
  const rest = rows.length - shown.length
  return <div className="fc2-hist">
    {rest > 0 ? <p key="m" className="fc2-hist-more">{`${plural(rest, 'earlier round', 'earlier rounds')} in the Inspector`}</p> : null}
    <table key="t" className="fc2-hist-t" data-eq={cols.length === 2 && cols.every(c => c.kind === undefined) ? 'true' : undefined}>
      <caption key="c" className="fc2-sr-only">{'Earlier rounds, oldest first'}</caption>
      <thead key="h"><tr>
        <th key="r" scope="col">{'Round'}</th>
        {cols.map(c => <th key={c.label} scope="col" data-kind={c.kind}>{c.label}</th>)}
      </tr></thead>
      <tbody key="b">{shown.map(r => <tr key={r.key}>
        <th key="r" scope="row">{r.index === null ? DASH : String(r.index)}</th>
        {r.cells.map((c, i) => <td key={String(i)} data-kind={cols[i]?.kind}>{c}</td>)}
      </tr>)}</tbody>
    </table>
  </div>
}

/** Every round but the newest (the current one, pinned above the hairline). */
const earlier = (u: UnitDetailV2): readonly RoundV2[] => u.rounds.slice(0, -1)
const rowOf = (r: RoundV2, cells: readonly ReactNode[]): HistRow => ({ key: `r${r.index}`, index: r.index, cells })

export function BuildHistory({ unit, taxonomy }: { unit: UnitDetailV2; taxonomy: Tax }) {
  const rows = earlier(unit).flatMap(r => {
    const c = r.cards.filter(isBuild).at(-1)
    if (c === undefined) return []
    const done = <ToneGlyph tone={c.status === 'done' ? 'ok' : 'muted'} />
    return [rowOf(r, [<Cell key="b" glyph={done} word={laneWord(cardLane(c), taxonomy, false)} />, secs(c.active_seconds)])]
  })
  return <History cols={[{ label: 'Build' }, { label: 'Time', kind: 'time' }]} rows={rows} />
}

const ratio = (m: MechanicalRunV2) => `${m.harness_passed}/${m.harness_total}`

/** Earlier rounds' governing receipts (an older backend serves none: no table). Formal replaces Time when any shown
 * round ran it. */
export function MechHistory({ unit }: { unit: UnitDetailV2 }) {
  const rounds = earlier(unit).filter((r): r is RoundV2 & { mechanical: NonNullable<RoundV2['mechanical']> } => r.mechanical != null)
  const formal = rounds.slice(-ROUNDS_MAX).some(r => r.mechanical.formal !== null)
  const rows = rounds.map(r => {
    const m = r.mechanical
    const last = !formal ? secs(m.duration_seconds) : m.formal === null ? DASH : <Cell key="f" glyph={<StateGlyph state={m.formal} />} word={stateWord(m.formal)} />
    return rowOf(r, [<Cell key="h" glyph={<StateGlyph state={harnessRunState(m)} />} word={ratio(m)} />, last])
  })
  return <History cols={[{ label: 'Harness' }, formal ? { label: 'Formal' } : { label: 'Time', kind: 'time' }]} rows={rows} />
}

/** One check's cell in a round: its served verdict, else its newest Card's served word; none ran: `—`. */
function checkCell(r: RoundV2, phase: string, taxonomy: Tax): ReactNode {
  const v = r.verdicts[phase]
  if (v !== undefined) return <Cell key={phase} glyph={<ToneGlyph tone={verdictTone(taxonomy, v)} />} word={verdictLabel(taxonomy, v)} />
  const c: CardV2 | undefined = r.cards.filter(x => x.phase === phase).at(-1)
  if (c === undefined) return DASH
  const lane = cardLane(c)
  return <Cell key={phase} glyph={<EarlierGlyph lane={lane} taxonomy={taxonomy} />} word={laneWord(lane, taxonomy, true)} />
}

/** Both built-in checks always head the table (a check a round did not run reads `—`), then any other served phase. */
const CHECK_COLS: readonly string[] = ['verify-code', 'verify-behavior']

export function AiHistory({ unit, taxonomy }: { unit: UnitDetailV2; taxonomy: Tax }) {
  const rounds = earlier(unit).filter(r => r.cards.some(isVerify))
  const phases = phaseOrder([...CHECK_COLS, ...rounds.slice(-ROUNDS_MAX).flatMap(r => r.cards.filter(isVerify).map(c => c.phase ?? ''))])
  return <History cols={phases.map(p => ({ label: phaseName(taxonomy, p) }))} rows={rounds.map(r => rowOf(r, phases.map(p => checkCell(r, p, taxonomy))))} />
}
