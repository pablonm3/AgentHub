import { describe, expect, it } from 'vitest'
import { isTicketsPath, ticketAddress, ticketIdAt } from './ticketAddress'

describe('the address of a ticket', () => {
  it('names the ticket by its key', () => {
    expect(ticketAddress(39)).toBe('/tickets/AH-39')
  })

  it('reads back every address it writes, with or without a trailing slash', () => {
    for (const id of [1, 39, 1200]) {
      expect(ticketIdAt(ticketAddress(id))).toBe(id)
      expect(ticketIdAt(`${ticketAddress(id)}/`)).toBe(id)
    }
  })

  it('answers null for a path that names no ticket', () => {
    for (const path of [
      '/',
      '/tickets',
      '/tickets/',
      '/tickets/abc',
      '/tickets/39',
      '/tickets/ah-39',
      '/tickets/AH-',
      '/tickets/AH-3x',
      '/tickets/AH-39/comments',
      '/AH-39',
      '/settings/memory-flushes',
      '/tickets/AH-99999999999999999999', // above what a JavaScript number holds exactly
    ]) {
      expect(ticketIdAt(path), path).toBeNull()
    }
  })

  it('tells the paths under /tickets from the others', () => {
    for (const path of ['/tickets', '/tickets/', '/tickets/abc', '/tickets/AH-39']) expect(isTicketsPath(path), path).toBe(true)
    for (const path of ['/', '/ticketsx', '/settings/memory-flushes', '/api/tickets/1']) expect(isTicketsPath(path), path).toBe(false)
  })
})
