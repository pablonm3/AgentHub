import { useRef, useState, type DragEvent } from 'react'
import { api, type Ticket, type User } from './api'
import AddTicketForm from './AddTicketForm'
import { archivedCards, cardsOf, isAlreadyAt, onBoard, positionFor } from './lib/board'
import { formatRelative } from './lib/format'
import {
  applyTicketDetail,
  findUser,
  loadTickets,
  moveTicketLocally,
  notifyError,
  openTicket,
  serverNow,
  useAppState,
  userName,
} from './store'
import { color, font, pageTitle } from './theme'
import { Avatar, CommentIcon, CreatorBadge, EmptyState, PlusIcon, StatusPill } from './ui'

/** Move a ticket to a stage (before a card, or at the end) and save it. */
export function moveTicket(tickets: Ticket[], id: number, stage: string, beforeId: number | null): void {
  const ticket = tickets.find((t) => t.id === id)
  if (!ticket || beforeId === id) return
  if (isAlreadyAt(tickets, id, stage, beforeId)) return
  const position = positionFor(tickets, id, stage, beforeId)
  moveTicketLocally(id, stage, position)
  api
    .updateTicket(id, { stage, position })
    .then(applyTicketDetail)
    .catch((err) => {
      notifyError(err)
      void loadTickets()
    })
}

export default function Board() {
  const { boot, tickets } = useAppState()
  const [addingIn, setAddingIn] = useState<string | null>(null)
  const [showArchived, setShowArchived] = useState(false)
  const [dragging, setDragging] = useState<number | null>(null)
  const [dragOver, setDragOver] = useState<string | null>(null)
  const dragId = useRef<number | null>(null)

  if (!boot) return null
  const stages = boot.stages
  const total = onBoard(tickets).length
  const archivedCount = tickets.length - total

  const endDrag = () => {
    dragId.current = null
    setDragging(null)
    setDragOver(null)
  }
  const drop = (stage: string, beforeId: number | null) => {
    const id = dragId.current
    endDrag()
    if (id !== null) moveTicket(tickets, id, stage, beforeId)
  }

  return (
    <main style={{ display: 'flex', flexDirection: 'column', flex: '1 1 auto', minWidth: 0 }}>
      <div
        style={{
          display: 'flex',
          flexWrap: 'wrap',
          alignItems: 'flex-end',
          justifyContent: 'space-between',
          gap: '8px 24px',
          padding: '24px 24px 16px',
        }}
      >
        <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
          <h1 style={pageTitle}>AgentHub board</h1>
          <p style={{ margin: 0, color: color.muted }}>
            {total} {total === 1 ? 'card' : 'cards'} across {stages.length} stages
          </p>
        </div>
        <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', justifyContent: 'flex-end', gap: '8px 16px' }}>
          <p style={{ margin: 0, color: color.muted, fontSize: 13 }}>
            {showArchived
              ? 'Open an archived ticket to read it, or to move it back to a stage.'
              : 'Drag a card to another stage, or open it to move, assign and comment.'}
          </p>
          <ArchivedToggle on={showArchived} count={archivedCount} onClick={() => setShowArchived(!showArchived)} />
        </div>
      </div>
      {showArchived ? (
        <ArchivedTickets tickets={tickets} users={boot.users} />
      ) : (
        <div style={{ display: 'flex', alignItems: 'flex-start', gap: 14, padding: '0 24px 32px', overflowX: 'auto' }}>
          {stages.map((stage) => (
            <Column
              key={stage.id}
              stage={stage}
              cards={cardsOf(tickets, stage.id)}
              users={boot.users}
              onAdd={() => setAddingIn(stage.id)}
              highlighted={dragging !== null && dragOver === stage.id}
              fadedId={dragging}
              onDragOverColumn={() => {
                if (dragOver !== stage.id) setDragOver(stage.id)
              }}
              onDragStartCard={(ticket) => {
                dragId.current = ticket.id
                // Fade only after the browser has captured the drag image; the ref holds the id meanwhile.
                window.setTimeout(() => setDragging(ticket.id), 0)
              }}
              onDragEnd={endDrag}
              onDrop={(beforeId) => drop(stage.id, beforeId)}
            />
          ))}
        </div>
      )}
      {addingIn !== null && <AddTicketForm stageId={addingIn} onClose={() => setAddingIn(null)} />}
    </main>
  )
}

/** The header button that shows the archived tickets in place of the columns, with their number. */
function ArchivedToggle({ on, count, onClick }: { on: boolean; count: number; onClick: () => void }) {
  return (
    <button
      type="button"
      className="wb-ghost"
      aria-pressed={on}
      onClick={onClick}
      style={{
        display: 'inline-flex',
        alignItems: 'center',
        gap: 8,
        minHeight: 44,
        padding: '0 14px',
        border: `1px solid ${on ? color.ink : color.line}`,
        borderRadius: 999,
        background: on ? color.ink : color.surface,
        color: on ? '#FFFFFF' : color.ink,
        fontSize: 13,
        fontWeight: 600,
      }}
    >
      Archived
      <span
        style={{
          minWidth: 22,
          padding: '1px 7px',
          borderRadius: 999,
          background: on ? color.ink2 : color.chip,
          color: on ? '#FFFFFF' : color.ink2,
          fontSize: 12,
          lineHeight: '16px',
          textAlign: 'center',
        }}
      >
        {count}
      </span>
    </button>
  )
}

/** The archived tickets, the most recently archived first; a card opens its dialog, as on the board. */
export function ArchivedTickets({ tickets, users }: { tickets: Ticket[]; users: User[] }) {
  const cards = archivedCards(tickets)
  const now = serverNow()
  return (
    <section aria-label="Archived" style={{ padding: '0 24px 32px' }}>
      {cards.length === 0 ? (
        <EmptyState>
          No archived tickets. A ticket moves here 7 days after it enters Done, or when you archive it from its card.
        </EmptyState>
      ) : (
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(min(256px, 100%), 1fr))', gap: 10 }}>
          {cards.map((ticket) => (
            <Card
              key={ticket.id}
              ticket={ticket}
              assignee={findUser(users, ticket.assignee_id)}
              creator={findUser(users, ticket.created_by_id)}
              note={ticket.archived_at ? `Archived ${formatRelative(ticket.archived_at, now)}` : 'Archived'}
            />
          ))}
        </div>
      )}
    </section>
  )
}

/** One stage of the board: header and count, its cards, the empty state and the "Add a card" button. */
function Column({
  stage,
  cards,
  users,
  onAdd,
  highlighted,
  fadedId,
  onDragOverColumn,
  onDragStartCard,
  onDragEnd,
  onDrop,
}: {
  stage: { id: string; name: string }
  cards: Ticket[]
  users: User[]
  onAdd: () => void
  highlighted: boolean
  fadedId: number | null
  onDragOverColumn: () => void
  onDragStartCard: (ticket: Ticket) => void
  onDragEnd: () => void
  onDrop: (beforeId: number | null) => void
}) {
  return (
    <section
      aria-label={stage.name}
      onDragOver={(e: DragEvent) => {
        e.preventDefault()
        e.dataTransfer.dropEffect = 'move'
        onDragOverColumn()
      }}
      onDrop={(e: DragEvent) => {
        e.preventDefault()
        onDrop(null)
      }}
      style={{
        flex: '1 0 256px',
        maxWidth: 380,
        display: 'flex',
        flexDirection: 'column',
        gap: 10,
        padding: 12,
        borderRadius: 12,
        background: color.column,
        boxShadow: `inset 0 0 0 2px ${highlighted ? color.accent : 'transparent'}`,
      }}
    >
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8, padding: '2px 4px' }}>
        <h2 style={{ margin: 0, fontFamily: font.display, fontSize: 15, lineHeight: '20px', fontWeight: 600 }}>
          {stage.name}
        </h2>
        <span
          style={{
            minWidth: 26,
            padding: '2px 8px',
            borderRadius: 999,
            background: color.surface,
            color: color.ink2,
            fontSize: 12,
            lineHeight: '16px',
            fontWeight: 600,
            textAlign: 'center',
          }}
        >
          {cards.length}
        </span>
      </div>
      <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
        {cards.map((ticket) => (
          <Card
            key={ticket.id}
            ticket={ticket}
            assignee={findUser(users, ticket.assignee_id)}
            creator={findUser(users, ticket.created_by_id)}
            faded={fadedId === ticket.id}
            onDragStart={(e) => {
              e.dataTransfer.effectAllowed = 'move'
              try {
                e.dataTransfer.setData('text/plain', ticket.key)
              } catch {
                // Some browsers refuse custom drag data; the ref carries the id anyway.
              }
              onDragStartCard(ticket)
            }}
            onDragEnd={onDragEnd}
            onDrop={(e) => {
              e.preventDefault()
              e.stopPropagation()
              onDrop(ticket.id)
            }}
          />
        ))}
      </div>
      {cards.length === 0 && <EmptyState compact>No cards here. Drop one in or add a card.</EmptyState>}
      <button
        type="button"
        className="wb-ghost"
        onClick={onAdd}
        style={{
          display: 'flex',
          alignItems: 'center',
          gap: 8,
          width: '100%',
          minHeight: 44,
          padding: '0 10px',
          border: 0,
          borderRadius: 9,
          background: 'transparent',
          color: color.ink2,
          fontSize: 13,
          fontWeight: 600,
          textAlign: 'left',
        }}
      >
        <PlusIcon />
        Add a card
      </button>
    </section>
  )
}

/** A ticket's card; draggable only when given the drag handlers (a board column gives them, the archive does not). */
function Card({
  ticket,
  assignee,
  creator,
  faded = false,
  note,
  onDragStart,
  onDragEnd,
  onDrop,
}: {
  ticket: Ticket
  assignee: User | undefined
  creator: User | undefined
  faded?: boolean
  /** A muted line under the card's details. */
  note?: string
  onDragStart?: (e: DragEvent) => void
  onDragEnd?: () => void
  onDrop?: (e: DragEvent) => void
}) {
  const chips = [...(ticket.project ? [ticket.project] : []), ...(ticket.labels ?? [])]
  const draggable = onDragStart !== undefined
  return (
    <div
      className="wb-card"
      draggable={draggable}
      onDragStart={onDragStart}
      onDragEnd={onDragEnd}
      onDragOver={onDrop ? (e: DragEvent) => e.preventDefault() : undefined}
      onDrop={onDrop}
      style={{
        display: 'flex',
        flexDirection: 'column',
        gap: 6,
        padding: 12,
        background: color.surface,
        border: `1px solid ${color.line}`,
        borderRadius: 10,
        cursor: draggable ? 'grab' : undefined,
        opacity: faded ? 0.4 : 1,
      }}
    >
      {chips.length > 0 && (
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
          {chips.map((text, i) => (
            <span
              key={`${i}-${text}`}
              title={i === 0 && ticket.project ? 'Project' : 'Label'}
              style={{
                padding: '2px 8px',
                borderRadius: 6,
                background: color.chip,
                color: color.ink2,
                fontSize: 11,
                lineHeight: '16px',
                fontWeight: 600,
              }}
            >
              {text}
            </span>
          ))}
        </div>
      )}
      <button
        type="button"
        onClick={() => openTicket(ticket.id)}
        style={{
          display: 'flex',
          alignItems: 'center',
          width: '100%',
          minHeight: 44,
          padding: '2px 0',
          border: 0,
          background: 'transparent',
          color: color.ink,
          fontSize: 14,
          lineHeight: '20px',
          fontWeight: 600,
          textAlign: 'left',
          overflowWrap: 'anywhere',
        }}
      >
        {ticket.title}
      </button>
      <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: '6px 10px' }}>
        <span style={{ fontFamily: font.mono, fontSize: 12, lineHeight: '16px', color: color.muted }}>{ticket.key}</span>
        {ticket.comment_count > 0 && (
          <span
            title="Comments"
            style={{ display: 'inline-flex', alignItems: 'center', gap: 4, color: color.muted, fontSize: 12, lineHeight: '16px' }}
          >
            <CommentIcon />
            {ticket.comment_count}
          </span>
        )}
        {ticket.task_status && (
          <StatusPill status={ticket.task_status} small waitingOn={ticket.task_waiting_on ? userName(ticket.task_waiting_on) : undefined} />
        )}
        <div style={{ display: 'flex', alignItems: 'center', gap: 6, marginLeft: 'auto', paddingLeft: 6 }}>
          <CreatorBadge user={creator} />
          <Avatar user={assignee} size={26} />
        </div>
      </div>
      {note && <span style={{ color: color.muted, fontSize: 12, lineHeight: '16px' }}>{note}</span>}
    </div>
  )
}
