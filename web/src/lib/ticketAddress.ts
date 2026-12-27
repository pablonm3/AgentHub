// A ticket's own address, `/tickets/AH-<id>`: written when the ticket opens, read at page load.

export const TICKETS_PATH = '/tickets'

/** `/tickets/AH-39` for ticket 39. `AH-<id>` is the key the server derives (`ticket_key` in agenthub/tasks.py). */
export function ticketAddress(id: number): string {
  return `${TICKETS_PATH}/AH-${id}`
}

/** The id of the ticket a path names; null for any other path, `/tickets/39` and `/tickets/abc` included. */
export function ticketIdAt(pathname: string): number | null {
  const match = /^\/tickets\/AH-(\d+)\/?$/.exec(pathname)
  if (!match) return null
  const id = Number(match[1])
  return Number.isSafeInteger(id) ? id : null
}

/** True for `/tickets` and every path under it, whether or not it names a ticket. */
export function isTicketsPath(pathname: string): boolean {
  return pathname === TICKETS_PATH || pathname.startsWith(`${TICKETS_PATH}/`)
}
