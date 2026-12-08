// The page "Memory flushes" (`/settings/memory-flushes`): every memory flush session, newest first,
// 50 per page, with the task that started it, its model and tokens, its result and what it changed.
// Its filters and its page number are in the address; the list is loaded through the store.

import { useEffect, type CSSProperties } from 'react'
import type { FlushEntry, FlushSession, User } from './api'
import { formatDuration, formatTokens } from './lib/format'
import { flushResult, type FlushesView } from './lib/memoryFlushes'
import { findUser, loadMemoryFlushes, openMemoryFlushes, openTask, openTicket, setTab, useAppState, userName } from './store'
import { color, font, pageTitle } from './theme'
import { Avatar, Button, EmptyState, KnowledgeFileLink, TaskLinkButton } from './ui'

export default function MemoryFlushesPage() {
  const { boot, flushesView, flushes } = useAppState()
  useEffect(() => {
    // also the first load when the app was opened at the page's address
    void loadMemoryFlushes()
  }, [])
  if (!boot || !flushesView) return null
  const view = flushesView
  const filtered = view.last7Days || view.changedOnly
  const setFilter = (patch: Partial<FlushesView>) => openMemoryFlushes({ ...view, ...patch, page: 1 })
  const pages = flushes ? Math.max(1, Math.ceil(flushes.summary.sessions / flushes.page_size)) : 1

  return (
    <main
      style={{
        display: 'flex',
        flexDirection: 'column',
        gap: 18,
        width: '100%',
        maxWidth: 920,
        margin: '0 auto',
        padding: '24px 24px 40px',
      }}
    >
      <div>
        <Button kind="ghost" compact onClick={() => setTab('settings')} style={{ paddingLeft: 0, color: color.accentInk }}>
          ← Settings
        </Button>
      </div>
      <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
        <h1 style={pageTitle}>Memory flushes</h1>
        <p style={{ margin: 0, color: color.muted }}>
          Every memory flush session: when it ran, for which task, what it used and what it changed in the knowledge bases.
        </p>
      </div>
      <div role="group" aria-label="Filters" style={{ display: 'flex', flexWrap: 'wrap', gap: '8px 20px', fontSize: 13 }}>
        <label style={filterLabel}>
          <input
            id="flushes-last-7-days"
            type="checkbox"
            checked={view.last7Days}
            onChange={(e) => setFilter({ last7Days: e.target.checked })}
          />
          Last 7 days
        </label>
        <label style={filterLabel}>
          <input
            id="flushes-changed-only"
            type="checkbox"
            checked={view.changedOnly}
            onChange={(e) => setFilter({ changedOnly: e.target.checked })}
          />
          Only sessions that changed something
        </label>
      </div>
      {flushes === null ? (
        <p style={{ margin: 0, color: color.muted }}>Loading…</p>
      ) : (
        <>
          <p data-flush-summary="true" style={{ margin: 0, color: color.ink2, fontSize: 13 }}>
            {flushes.summary.sessions} sessions · <span title={`${flushes.summary.tokens} tokens`}>{formatTokens(flushes.summary.tokens)}</span>{' '}
            tokens · {flushes.summary.facts_added} facts added
          </p>
          {flushes.sessions.length === 0 ? (
            <EmptyState>
              {flushes.summary.sessions > 0
                ? 'No session on this page.'
                : filtered
                  ? 'No session matches these filters.'
                  : 'No flush session yet.'}
            </EmptyState>
          ) : (
            flushes.sessions.map((session) => (
              <SessionRow key={session.id} session={session} user={findUser(boot.users, session.task.ai_user_id)} />
            ))
          )}
          {(pages > 1 || view.page > 1) && (
            <nav aria-label="Pages" style={{ display: 'flex', alignItems: 'center', gap: 12, fontSize: 13 }}>
              <Button kind="outline" compact disabled={view.page <= 1} onClick={() => openMemoryFlushes({ ...view, page: view.page - 1 })}>
                Newer
              </Button>
              <span style={{ color: color.muted }}>
                Page {view.page} of {pages}
              </span>
              <Button kind="outline" compact disabled={view.page >= pages} onClick={() => openMemoryFlushes({ ...view, page: view.page + 1 })}>
                Older
              </Button>
            </nav>
          )}
        </>
      )}
    </main>
  )
}

const filterLabel: CSSProperties = { display: 'inline-flex', alignItems: 'center', gap: 8, fontWeight: 600 }

const linkLook: CSSProperties = {
  padding: 0,
  border: 0,
  background: 'transparent',
  color: color.accentInk,
  fontSize: 13,
  fontWeight: 600,
  textAlign: 'left',
  overflowWrap: 'anywhere',
}

function SessionRow({ session, user }: { session: FlushSession; user: User | undefined }) {
  const started = new Date(session.started_at)
  const ticket = session.ticket
  return (
    <article
      data-flush-session={session.id}
      style={{
        display: 'flex',
        flexDirection: 'column',
        gap: 8,
        padding: 14,
        background: color.surface,
        border: `1px solid ${color.line}`,
        borderRadius: 12,
      }}
    >
      <header style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'baseline', gap: '4px 14px', fontSize: 13 }}>
        <span title={started.toISOString()}>{started.toLocaleString()}</span>
        <span title="How long it took" style={{ fontFamily: font.mono, fontSize: 12, color: color.muted }}>
          {session.duration_ms === null ? '–' : formatDuration(session.duration_ms)}
        </span>
        <span style={{ fontFamily: font.mono, fontSize: 12, color: color.ink2 }} title="The model this session ran on">
          {session.model}
        </span>
        <span style={{ fontFamily: font.mono, fontSize: 12, color: color.ink2 }} title={`${session.tokens} tokens`}>
          {formatTokens(session.tokens)} tokens
        </span>
        <span
          style={{
            marginLeft: 'auto',
            fontWeight: 600,
            color: session.outcome === 'failed' ? color.errorInk : color.ink,
            overflowWrap: 'anywhere',
          }}
        >
          {flushResult(session)}
        </span>
      </header>
      <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: '4px 14px' }}>
        <button type="button" onClick={() => openTask(session.task.id)} style={linkLook}>
          Task {session.task.id} · {session.task.display_title}
        </button>
        {ticket && (
          <button type="button" onClick={() => openTicket(ticket.id)} style={linkLook}>
            {ticket.key} · {ticket.title}
          </button>
        )}
        <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontSize: 13, color: color.ink2 }}>
          <Avatar user={user} size={20} ring="none" />
          {user?.name ?? session.task.ai_user_id}
        </span>
      </div>
      {session.entries.length > 0 && (
        <ul style={{ display: 'flex', flexDirection: 'column', gap: 4, margin: 0, padding: 0, listStyle: 'none', fontSize: 13 }}>
          {session.entries.map((entry, i) => (
            <li key={i} style={{ overflowWrap: 'anywhere' }}>
              <EntryText entry={entry} />
            </li>
          ))}
        </ul>
      )}
    </article>
  )
}

/** One change of a session, worded as its line on the task. */
// same wording as handed_line / not_saved_line in agenthub/knowledge_notes.py and the regexes of lib/knowledgeLine.ts
function EntryText({ entry }: { entry: FlushEntry }) {
  const tag = (
    <span style={{ display: 'inline-block', minWidth: 62, color: color.muted, fontFamily: font.mono, fontSize: 12 }}>{entry.what}</span>
  )
  switch (entry.what) {
    case 'created':
    case 'changed':
      return (
        <>
          {tag} <KnowledgeFileLink base={entry.knowledge_base ?? ''} name={entry.file ?? ''} />: {entry.sentence}
        </>
      )
    case 'removed':
      return (
        <>
          {tag}{' '}
          <span style={{ fontFamily: font.mono }}>{`${entry.knowledge_base}/${entry.file}`}</span>
          : {entry.sentence}
        </>
      )
    case 'handed':
      return entry.child_task_id === null ? (
        <>
          Handed to {userName(entry.ai_user_id ?? '')}: {entry.sentence}
        </>
      ) : (
        <>
          Handed to {userName(entry.ai_user_id ?? '')} (<TaskLinkButton taskId={entry.child_task_id} />): {entry.sentence}
        </>
      )
    case 'not_saved':
      return (
        <>
          Not saved, concerns {userName(entry.ai_user_id ?? '')}, and no task was created for it: {entry.sentence}
        </>
      )
  }
}
