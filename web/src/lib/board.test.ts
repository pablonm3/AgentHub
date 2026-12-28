import { describe, expect, it } from 'vitest'
import { ARCHIVED, archivedCards, cardsOf, onBoard, positionFor } from './board'

const cards = [
  { id: 1, stage: 'todo', position: 2 },
  { id: 2, stage: 'todo', position: 1 },
  { id: 3, stage: 'todo', position: 3 },
  { id: 4, stage: 'done', position: 1 },
]

describe('cardsOf', () => {
  it('orders a stage by position', () => {
    expect(cardsOf(cards, 'todo').map((c) => c.id)).toEqual([2, 1, 3])
    expect(cardsOf(cards, 'backlog')).toEqual([])
  })
})

describe('positionFor', () => {
  it('puts a card at the end of a column, or first in an empty one', () => {
    expect(positionFor(cards, 4, 'todo', null)).toBe(4)
    expect(positionFor(cards, 2, 'backlog', null)).toBe(1)
  })

  it('puts a card between its new neighbours', () => {
    expect(positionFor(cards, 4, 'todo', 1)).toBe(1.5)
    expect(positionFor(cards, 4, 'todo', 2)).toBe(0)
  })

  it('ignores the moving card itself when it stays in its column', () => {
    expect(positionFor(cards, 2, 'todo', 3)).toBe(2.5)
    expect(positionFor(cards, 3, 'todo', null)).toBe(3)
  })
})

describe('the archive', () => {
  const withArchive = [
    { id: 1, stage: 'done', position: 1, archived_at: null },
    { id: 2, stage: ARCHIVED, position: 1, archived_at: '2026-12-01T10:00:00Z' },
    { id: 3, stage: ARCHIVED, position: 2, archived_at: '2026-12-03T10:00:00Z' },
    { id: 4, stage: ARCHIVED, position: 3, archived_at: '2026-12-01T10:00:00Z' },
    { id: 5, stage: 'todo', position: 1, archived_at: null },
  ]

  it('leaves the archived cards off the board', () => {
    expect(onBoard(withArchive).map((c) => c.id)).toEqual([1, 5])
  })

  it('lists only the archived cards, newest archive time first, the higher id first at the same time', () => {
    expect(archivedCards(withArchive).map((c) => c.id)).toEqual([3, 4, 2])
    expect(archivedCards(onBoard(withArchive))).toEqual([])
  })
})
