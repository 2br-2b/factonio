import type { TaxonomyResponse, UnitSummaryV2 } from '../../types/api.generated'
import { INSPECTOR_STAGES } from '../../api/routes'
import { taxonomyLabel } from '../../api/v2'
import { DoneSection, doneMix, splitDone } from '../../components/DoneSection'
import { Spine } from '../../components/Spine'

/** The served labels of the four unit stages (Build … Merge Gate), oldest first; raw codes until taxonomy loads. */
export const unitStageLabels = (taxonomy: TaxonomyResponse | undefined): string[] =>
  INSPECTOR_STAGES.slice(2).map(code => taxonomyLabel(taxonomy, 'stages', code))

/** A served unit `state` code as words (`gate_wait` → `gate wait`). */
export const stateWords = (state: string): string => state.replace(/_/g, ' ')

/** One unit row: the 4-dot spine, title and served state; a click opens it in the Inspector (`current` while open). */
export function UnitRow({ unit, labels, onOpen, current = false }: { unit: Pick<UnitSummaryV2, 'key' | 'title' | 'state' | 'spine'>; labels: readonly string[]; onOpen: () => void; current?: boolean }) {
  return <li className="fc2-unit" data-unit={unit.key} data-state={unit.state}>
    <button type="button" className="fc2-unit-row" data-action="open-unit" aria-current={current ? 'true' : undefined} onClick={onOpen}>
      <Spine key="s" states={unit.spine} labels={labels} />
      <span key="t" className="fc2-unit-title">{unit.title}</span>
      <span key="st" className="fc2-unit-state">{stateWords(unit.state)}</span>
    </button>
  </li>
}

type ListedUnit = Pick<UnitSummaryV2, 'key' | 'title' | 'state' | 'spine' | 'activity'>

interface UnitListProps {
  units: readonly ListedUnit[]
  labels: readonly string[]
  /** The `Done · N` region's DOM id (unique per surface and workstream). */
  doneId: string
  current: (key: string) => boolean
  onOpen: (key: string) => void
}

/**
 * A workstream's unit rows in served order: those not done, then a trailing `Done · N` over the served `merged` /
 * `closed` ones (collapsed while mixed, expanded when all are done; none, no control). A new mix remounts it at its
 * default; a refresh keeps the choice.
 */
export function UnitList({ units, labels, doneId, current, onOpen }: UnitListProps) {
  const { rest, done } = splitDone(units)
  const mix = doneMix(units)
  const rows = (list: readonly ListedUnit[], key: string) => <ul key={key} className="fc2-units">
    {list.map(u => <UnitRow key={u.key} unit={u} labels={labels} current={current(u.key)} onOpen={() => onOpen(u.key)} />)}
  </ul>
  return <>
    {rest.length > 0 ? rows(rest, 'rest') : null}
    {mix === 'none' ? null : <DoneSection key={`done:${mix}`} id={doneId} count={done.length} defaultOpen={mix === 'all'}>{rows(done, 'done')}</DoneSection>}
  </>
}
