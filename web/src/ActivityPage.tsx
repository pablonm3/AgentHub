import { useEffect } from 'react'
import { api, type ActivityItem } from './api'
import CommentBox from './CommentBox'
import { formatRelative } from './lib/format'
import { knowledgeLines } from './lib/knowledgeLine'
import {
  findUser,
  markSeen,
  openTask,
  openTicket,
  refresh,
  serverNow,
  useAppState,
} from './store'
import { color, font, pageTitle } from './theme'
import { AgentHubBadge, Avatar, Button, EmptyState, KnowledgeNote, Markdown } from './ui'

/** The AI comments Pablo has not answered yet, newest first, each with a reply box. A reply here, a comment on the
 *  ticket or a message in the task's chat takes them off the list (the server marks them answered). */
export default function ActivityPage() {
  const { boot, activity } = useAppState()

  useEffect(() => {
    void markSeen()
  }, [])

  if (!boot) return null
  const handles = boot.users.map((u) => u.handle)
  const now = serverNow()

  const reply = async (item: ActivityItem, body: string) => {
    await api.comment(item.ticket.id, body, item.comment.id)
    refresh('activity', 'tasks', 'tickets')
  }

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
      <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
        <h1 style={pageTitle}>Activity</h1>
        <p style={{ margin: 0, color: color.muted }}>
          The AI comments you have not answered yet, newest first. A reply here, a comment on the ticket or a
          message in the task's chat takes them off this list.
        </p>
      </div>
      {activity.length === 0 && (
        <EmptyState>No unanswered AI comments.</EmptyState>
      )}
      {activity.map((item) => {
        // the AI user whose task gets a reply; AgentHub's own comment is stored under that task's AI user
        const author = findUser(boot.users, item.ai_user_id) ?? findUser(boot.users, item.comment.author_id)
        const byAgentHub = item.comment.kind === 'knowledge'
        return (
          <article
            key={item.comment.id}
            style={{
              display: 'flex',
              flexDirection: 'column',
              gap: 10,
              padding: 16,
              background: color.surface,
              border: `1px solid ${color.line}`,
              borderRadius: 12,
            }}
          >
            <header style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: '4px 10px' }}>
              {byAgentHub ? <AgentHubBadge size={30} /> : <Avatar user={author} size={30} ring="none" />}
              <span style={{ fontWeight: 600 }}>{byAgentHub ? 'AgentHub' : (author?.name ?? item.ai_user_id)}</span>
              <span style={{ color: color.muted, fontSize: 13 }}>on</span>
              <button
                type="button"
                onClick={() => openTicket(item.ticket.id)}
                style={{
                  display: 'inline-flex',
                  alignItems: 'baseline',
                  gap: 6,
                  minWidth: 0,
                  padding: 0,
                  border: 0,
                  background: 'transparent',
                  color: color.accentInk,
                  fontSize: 14,
                  fontWeight: 600,
                  textAlign: 'left',
                }}
              >
                <span style={{ fontFamily: font.mono, fontSize: 12 }}>{item.ticket.key}</span>
                <span style={{ overflowWrap: 'anywhere' }}>{item.ticket.title}</span>
              </button>
              <span style={{ marginLeft: 'auto', color: color.muted, fontSize: 12 }} title={item.comment.created_at}>
                {formatRelative(item.comment.created_at, now)}
              </span>
            </header>
            {byAgentHub ? (
              <KnowledgeNote lines={knowledgeLines(item.comment.body)} />
            ) : (
              <Markdown text={item.comment.body} handles={handles} style={{ lineHeight: '22px' }} />
            )}
            {item.task_id !== null && (
              <div>
                <Button kind="ghost" compact onClick={() => openTask(item.task_id as number)} style={{ color: color.accentInk, paddingLeft: 0 }}>
                  Open task
                </Button>
              </div>
            )}
            <CommentBox
              label={`Reply to ${author?.name ?? 'this comment'}`}
              hideLabel
              rows={2}
              placeholder={`Reply to ${author?.name ?? 'the AI user'}. Type @ to tag someone.`}
              onSubmit={(body) => reply(item, body)}
            />
          </article>
        )
      })}
    </main>
  )
}
