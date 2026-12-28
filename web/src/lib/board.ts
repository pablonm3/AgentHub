interface Placed {
  id: number
  stage: string
  position: number
}

/** The place of an archived ticket: a stage value outside the five board stages, so on no column. */
export const ARCHIVED = 'archived'

/** The cards on the board: every card that is not archived. */
export function onBoard<T extends Placed>(cards: T[]): T[] {
  return cards.filter((c) => c.stage !== ARCHIVED)
}

/** The archived cards, the most recently archived first; the higher id first at the same time. */
export function archivedCards<T extends Placed & { archived_at: string | null }>(cards: T[]): T[] {
  return cards
    .filter((c) => c.stage === ARCHIVED)
    .sort((a, b) => (b.archived_at ?? '').localeCompare(a.archived_at ?? '') || b.id - a.id)
}

/** The cards of one stage in board order: by position, then by id. */
export function cardsOf<T extends Placed>(cards: T[], stage: string): T[] {
  return cards.filter((c) => c.stage === stage).sort((a, b) => a.position - b.position || a.id - b.id)
}

/**
 * The position for `movingId` dropped into `stage`, before the card `beforeId`, or at the end
 * of the column when `beforeId` is null: halfway between its new neighbours.
 */
export function positionFor(cards: Placed[], movingId: number, stage: string, beforeId: number | null): number {
  const column = cardsOf(cards, stage).filter((c) => c.id !== movingId)
  const at = beforeId === null ? -1 : column.findIndex((c) => c.id === beforeId)
  if (at < 0) {
    const last = column[column.length - 1]
    return last ? last.position + 1 : 1
  }
  const next = column[at]
  const prev = column[at - 1]
  return prev ? (prev.position + next.position) / 2 : next.position - 1
}

/** True when `id` already sits in `stage` directly before `beforeId`, or already last when `beforeId` is null. */
export function isAlreadyAt(cards: Placed[], id: number, stage: string, beforeId: number | null): boolean {
  const column = cardsOf(cards, stage).map((c) => c.id)
  if (!column.includes(id)) return false
  if (beforeId === null) return column[column.length - 1] === id
  const before = column.indexOf(beforeId)
  return before > 0 && column[before - 1] === id
}
