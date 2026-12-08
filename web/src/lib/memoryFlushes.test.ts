import { describe, expect, it } from 'vitest'
import type { FlushEntry, FlushSession } from '../api'
import { flushesAddress, flushesQuery, flushesViewAt, flushResult, type FlushesView } from './memoryFlushes'

const view = (over: Partial<FlushesView> = {}): FlushesView => ({ last7Days: false, changedOnly: false, page: 1, ...over })

describe('the address of the page', () => {
  it('writes only what differs from both filters off on page 1', () => {
    expect(flushesQuery(view())).toBe('')
    expect(flushesQuery(view({ last7Days: true }))).toBe('?last_7_days=1')
    expect(flushesQuery(view({ changedOnly: true }))).toBe('?changed=1')
    expect(flushesQuery(view({ last7Days: true, changedOnly: true }))).toBe('?last_7_days=1&changed=1')
    expect(flushesQuery(view({ page: 2 }))).toBe('?page=2')
    expect(flushesQuery(view({ last7Days: true, changedOnly: true, page: 3 }))).toBe('?last_7_days=1&changed=1&page=3')
    expect(flushesAddress({})).toBe('/settings/memory-flushes')
    expect(flushesAddress({ last7Days: true })).toBe('/settings/memory-flushes?last_7_days=1')
  })

  it('reads back every address it writes', () => {
    for (const v of [
      view(),
      view({ last7Days: true }),
      view({ changedOnly: true }),
      view({ last7Days: true, changedOnly: true }),
      view({ page: 7 }),
      view({ last7Days: true, changedOnly: true, page: 2 }),
    ]) {
      const address = flushesAddress(v)
      const [path, query = ''] = address.split('?')
      expect(flushesViewAt(path, query ? `?${query}` : '')).toEqual(v)
    }
  })

  it('accepts a trailing slash and answers null for any other path', () => {
    expect(flushesViewAt('/settings/memory-flushes/', '?last_7_days=1')).toEqual(view({ last7Days: true }))
    for (const path of ['/', '/settings', '/settings/other', '/settings/memory-flushes/x']) {
      expect(flushesViewAt(path, '')).toBeNull()
    }
  })

  it('reads a page that is not a whole number from 1 up as page 1', () => {
    for (const page of ['0', 'x', '1.5', '-2', '']) expect(flushesViewAt('/settings/memory-flushes', `?page=${page}`)?.page).toBe(1)
  })
})

describe('the result of a session', () => {
  const entry = (what: FlushEntry['what']): FlushEntry => ({
    what,
    knowledge_base: what === 'handed' || what === 'not_saved' ? null : 'engineer',
    file: what === 'handed' || what === 'not_saved' ? null : `learned_${what}.md`,
    ai_user_id: what === 'handed' || what === 'not_saved' ? 'devops' : null,
    child_task_id: what === 'handed' ? 6 : null,
    sentence: 'A fact.',
  })
  const session = (outcome: FlushSession['outcome'], entries: FlushEntry[], error: string | null = null) => ({ outcome, entries, error })

  it('counts the files created or changed, and the removed ones apart', () => {
    expect(flushResult(session('completed', [entry('created'), entry('changed')]))).toBe('Saved 2')
    expect(flushResult(session('completed', [entry('created'), entry('removed'), entry('handed')]))).toBe('Saved 1, removed 1')
    expect(flushResult(session('completed', [entry('removed')]))).toBe('Saved 0, removed 1')
  })

  it('says nothing was saved for no entry and for facts about other roles only', () => {
    expect(flushResult(session('completed', []))).toBe('Nothing to save')
    expect(flushResult(session('completed', [entry('handed'), entry('not_saved')]))).toBe('Nothing to save')
  })

  it('names the reason of a failure, and a session that runs', () => {
    expect(flushResult(session('failed', [], 'usage limit reached'))).toBe('Failed: usage limit reached')
    expect(flushResult(session('failed', [entry('created')], 'the files are saved in the private folder, but were not pushed: x'))).toBe(
      'Failed: the files are saved in the private folder, but were not pushed: x',
    )
    expect(flushResult(session('running', []))).toBe('Running')
  })
})
