// The page "Memory flushes": its address with the filters and the page number, read back at page
// load, and the result text of one session. The API call uses the same query as the address.

import type { FlushSession } from '../api'

export interface FlushesView {
  /** Only the sessions started in the last 7 days: the "Last 7 days" row of Settings. */
  last7Days: boolean
  /** Only the sessions that created, changed or removed a file. */
  changedOnly: boolean
  /** From 1. */
  page: number
}

export const FLUSHES_PATH = '/settings/memory-flushes'

export const DEFAULT_FLUSHES_VIEW: FlushesView = { last7Days: false, changedOnly: false, page: 1 }

/** `?last_7_days=1&changed=1&page=2` with only the parts that differ from the default view; `''` for it. */
export function flushesQuery(view: FlushesView): string {
  const parts: string[] = []
  if (view.last7Days) parts.push('last_7_days=1')
  if (view.changedOnly) parts.push('changed=1')
  if (view.page > 1) parts.push(`page=${view.page}`)
  return parts.length ? `?${parts.join('&')}` : ''
}

/** The page's address for a view; missing parts take the default. */
export function flushesAddress(view: Partial<FlushesView>): string {
  return FLUSHES_PATH + flushesQuery({ ...DEFAULT_FLUSHES_VIEW, ...view })
}

/** The view an address names; null for any other path. A page that is not a whole number from 1 up reads as 1. */
export function flushesViewAt(pathname: string, search: string): FlushesView | null {
  if (pathname.replace(/\/+$/, '') !== FLUSHES_PATH) return null
  const params = new URLSearchParams(search)
  const on = (name: string) => ['1', 'true'].includes(params.get(name) ?? '')
  const page = params.get('page') ?? ''
  return {
    last7Days: on('last_7_days'),
    changedOnly: on('changed'),
    page: /^\d+$/.test(page) && Number(page) >= 1 ? Number(page) : 1,
  }
}

/** "Running", "Failed: <reason>", "Saved <n>", "Saved <n>, removed <m>" or "Nothing to save"; n counts the
 *  files created or changed, so the n of a period's rows add up to its "Facts added". */
export function flushResult(session: Pick<FlushSession, 'outcome' | 'error' | 'entries'>): string {
  if (session.outcome === 'running') return 'Running'
  if (session.outcome === 'failed') return `Failed: ${session.error ?? 'no reason was recorded'}`
  const saved = session.entries.filter((e) => e.what === 'created' || e.what === 'changed').length
  const removed = session.entries.filter((e) => e.what === 'removed').length
  if (saved === 0 && removed === 0) return 'Nothing to save'
  return removed > 0 ? `Saved ${saved}, removed ${removed}` : `Saved ${saved}`
}
