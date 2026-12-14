// The browser's address as the store writes and reads it. The suite has no DOM and the store reads
// the address when its module loads, so each test loads a fresh store at a chosen address, with
// `location`, `history`, `window` and `fetch` stubbed.

import { afterEach, describe, expect, it, vi } from 'vitest'
import type { Task, TicketDetail } from './api'
import type { Tab } from './store'

const STAGES = ['backlog', 'todo', 'in_progress', 'in_review', 'done']

const ticket = (id: number, stage = 'backlog') =>
  ({ id, key: `AH-${id}`, title: `Ticket ${id}`, stage, position: 0, comments: [], tasks: [] }) as unknown as TicketDetail

/** A store loaded at `address`; `answers` maps an API path to its JSON body, any other path answers 404. */
async function storeAt(address: string, answers: Record<string, unknown> = {}) {
  const url = new URL(address, 'http://127.0.0.1:8787')
  const written: string[] = []
  const fetched: string[] = []
  vi.stubGlobal('location', { pathname: url.pathname, search: url.search, hash: url.hash })
  vi.stubGlobal('history', { replaceState: (_state: unknown, _title: string, to: string) => written.push(to) })
  vi.stubGlobal('window', { setTimeout: () => 0 }) // notify() arms a timer to dismiss its notice
  vi.stubGlobal('fetch', async (path: string) => {
    fetched.push(path)
    const body = answers[path]
    if (body === undefined) return new Response(JSON.stringify({ message: 'not found' }), { status: 404 })
    return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } })
  })
  vi.resetModules()
  return { store: await import('./store'), written, fetched }
}

afterEach(() => {
  vi.unstubAllGlobals()
})

const TICKET_1 = { '/api/tickets/1': ticket(1) }

describe('opening a ticket', () => {
  it('puts the ticket in the address (AC1)', async () => {
    const { store, written } = await storeAt('/', TICKET_1)
    store.openTicket(1)
    expect(written.at(-1)).toBe('/tickets/AH-1')
    await store.loadTicketDetail()
    expect(written).toEqual(['/tickets/AH-1'])
  })

  it('puts the ticket in the address from "View ticket" of a task dialog (AC1)', async () => {
    const { store, written } = await storeAt('/', { ...TICKET_1, '/api/tasks/3': { id: 3, ticket_id: 1, events: [] } })
    store.openTask(3)
    store.viewTicketOf({ id: 3, ticket_id: 1 } as Task)
    expect(written.at(-1)).toBe('/tickets/AH-1')
    expect(store.getState().openTaskId).toBeNull()
    expect(store.getState().openTicketId).toBe(1)
  })

  it('keeps the address while the ticket changes stage or moves on the board (AC4)', async () => {
    const { store, written } = await storeAt('/', TICKET_1)
    store.openTicket(1)
    await store.loadTicketDetail()
    store.applyTicketDetail(ticket(1, 'done'))
    store.moveTicketLocally(1, 'in_review', 0)
    expect(written).toEqual(['/tickets/AH-1'])
    expect(store.getState().ticketDetail?.stage).toBe('done')
  })

  it('keeps the address while a task dialog is open on top, and after it closes (AC6)', async () => {
    const { store, written } = await storeAt('/', { ...TICKET_1, '/api/tasks/3': { id: 3, ticket_id: 1, events: [] } })
    store.openTicket(1)
    store.openTask(3)
    store.closeTask()
    await store.loadTicketDetail()
    expect(written).toEqual(['/tickets/AH-1'])
    expect(store.getState().openTicketId).toBe(1)
  })
})

describe('closing a ticket', () => {
  /** A reload at the address written last shows the same view with no ticket dialog. */
  async function expectReloadShows(address: string, view: { tab: Tab; flushesView: unknown }) {
    const { store } = await storeAt(address)
    expect(store.getState().openTicketId).toBeNull()
    expect(store.getState().tab).toBe(view.tab)
    expect(store.getState().flushesView).toEqual(view.flushesView)
  }

  it.each<Tab>(['board', 'tasks', 'activity', 'settings'])('returns the address to the tab below: %s (AC5)', async (tab) => {
    const { store, written } = await storeAt('/', TICKET_1)
    store.setTab(tab)
    store.openTicket(1)
    store.closeTicket()
    expect(written).toEqual([`/#${tab}`, '/tickets/AH-1', `/#${tab}`])
    await expectReloadShows(`/#${tab}`, { tab, flushesView: null })
  })

  it('returns the address to the page "Memory flushes" with its filters and page (AC5)', async () => {
    const { store, written } = await storeAt('/', TICKET_1)
    store.openMemoryFlushes({ last7Days: true, page: 2 })
    const view = store.getState().flushesView
    store.openTicket(1)
    store.closeTicket()
    const flushes = '/settings/memory-flushes?last_7_days=1&page=2'
    expect(written).toEqual([flushes, '/tickets/AH-1', flushes])
    expect(store.getState().flushesView).toBe(view)
    await expectReloadShows(flushes, { tab: 'settings', flushesView: view })
  })

  it('returns the address to the Board for a ticket opened from its address (AC5)', async () => {
    const { store, written } = await storeAt('/tickets/AH-1', TICKET_1)
    store.closeTicket()
    expect(written).toEqual(['/#board'])
    await expectReloadShows('/#board', { tab: 'board', flushesView: null })
  })

  it('sets the address of Settings when a knowledge file link closes the ticket (AC5)', async () => {
    const { store, written } = await storeAt('/', TICKET_1)
    store.openTicket(1)
    store.openKnowledgeFile('engineer', 'x.md')
    expect(written[0]).toBe('/tickets/AH-1')
    expect(written.at(-1)).toBe('/#settings')
    expect(store.getState().openTicketId).toBeNull()
    await expectReloadShows('/#settings', { tab: 'settings', flushesView: null })
  })
})

describe('the tab and "Memory flushes" addresses with no ticket open', () => {
  it('are written as before (AC8)', async () => {
    const { store, written } = await storeAt('/')
    store.setTab('tasks')
    store.openMemoryFlushes({ changedOnly: true })
    expect(written).toEqual(['/#tasks', '/settings/memory-flushes?changed=1'])
  })
})

describe('loading a ticket address', () => {
  it('opens the ticket over the Board and keeps the address (AC2)', async () => {
    const { store, written } = await storeAt('/tickets/AH-1', TICKET_1)
    expect(store.getState().openTicketId).toBe(1)
    expect(store.getState().tab).toBe('board')
    expect(store.getState().flushesView).toBeNull()
    await store.loadTicketDetail()
    expect(store.getState().ticketDetail?.id).toBe(1)
    expect(written).toEqual([])
  })

  it.each(STAGES)('opens the ticket in its current stage: %s (AC3)', async (stage) => {
    const { store, written } = await storeAt('/tickets/AH-1', { '/api/tickets/1': ticket(1, stage) })
    await store.loadTicketDetail()
    expect(store.getState().ticketDetail?.stage).toBe(stage)
    expect(written).toEqual([])
  })

  it('shows the Board with a notice for an id no ticket has (AC7)', async () => {
    const { store, written } = await storeAt('/tickets/AH-999')
    await store.loadTicketDetail()
    expect(store.getState().openTicketId).toBeNull()
    expect(store.getState().tab).toBe('board')
    expect(written.at(-1)).toBe('/#board')
    expect(store.getState().notices.map((n) => n.text)).toContain('That ticket no longer exists.')
  })

  it.each(['/tickets', '/tickets/', '/tickets/abc', '/tickets/39'])(
    'shows the Board with no notice for a path that names no ticket: %s (AC7)',
    async (address) => {
      const { store, written, fetched } = await storeAt(address)
      await store.loadTicketDetail()
      expect(store.getState().openTicketId).toBeNull()
      expect(store.getState().tab).toBe('board')
      expect(written).toEqual(['/#board'])
      expect(store.getState().notices).toEqual([])
      expect(fetched.filter((path) => path.startsWith('/api/tickets/'))).toEqual([])
    },
  )

  it.each<[string, Tab, unknown]>([
    ['/', 'board', null],
    ['/#board', 'board', null],
    ['/#tasks', 'tasks', null],
    ['/#activity', 'activity', null],
    ['/#settings', 'settings', null],
    ['/settings/memory-flushes', 'settings', { last7Days: false, changedOnly: false, page: 1 }],
    ['/settings/memory-flushes?last_7_days=1&page=2', 'settings', { last7Days: true, changedOnly: false, page: 2 }],
  ])('leaves every other address as before: %s (AC8)', async (address, tab, flushesView) => {
    const { store, written } = await storeAt(address)
    expect(store.getState().openTicketId).toBeNull()
    expect(store.getState().tab).toBe(tab)
    expect(store.getState().flushesView).toEqual(flushesView)
    expect(written).toEqual([])
  })
})
