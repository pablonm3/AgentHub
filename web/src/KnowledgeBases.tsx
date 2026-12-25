// The "Knowledge bases" section of Settings: the md files of each AI user's knowledge base and of the
// shared one in the private folder, and an editor for one open file per knowledge base. The server
// checks every name, so its refusal message is what Pablo reads.

import { useEffect, useRef, useState } from 'react'
import { api, errorMessage, type KnowledgeDeletion, type KnowledgeFile, type User } from './api'
import { clearKnowledgeTarget, loadKnowledge, useAppState } from './store'
import { color, font, input, sectionHeading, textarea } from './theme'
import { Avatar, Button, Card, FieldLabel } from './ui'

interface Note {
  ok: boolean
  text: string
}

const REACHES_NEW_TASKS = 'Tasks started from now on have it in their instructions.'

/** A write's note: its warning when the change was saved but not pushed, else `done`. */
function noteOf(result: { warning?: string }, done: string): Note {
  return result.warning ? { ok: false, text: result.warning } : { ok: true, text: done }
}

const mutedLine = { margin: 0, color: color.muted, fontSize: 13 } as const

/** A knowledge base: an AI user's (`user` set) or the shared one, by its id in the API. */
export interface KnowledgeBaseRef {
  id: string
  name: string
  user?: User
}

export const SHARED_BASE: KnowledgeBaseRef = { id: 'shared', name: 'Shared' }

export default function KnowledgeBases({ bases }: { bases: KnowledgeBaseRef[] }) {
  const { knowledge } = useAppState()
  useEffect(() => {
    void loadKnowledge()
  }, [])

  return (
    <section style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
      <h2 style={sectionHeading}>Knowledge bases</h2>
      <p style={mutedLine}>
        Markdown files loaded into each AI user's instructions when one of its tasks starts, the shared ones into
        every task; the AI users may add files, and the memory flush writes the files named learned_*.md. Stored in
        the private folder; every change here is committed and pushed.
      </p>
      {bases.map((b) => (
        <KnowledgeCard key={b.id} base={b} names={knowledge ? (knowledge[b.id] ?? []) : null} />
      ))}
    </section>
  )
}

/** The open file of a card: one read from the server, or a new one not created yet; null when none is open. */
type Opened = { kind: 'file'; file: KnowledgeFile } | { kind: 'new' } | null

/** The editor's React key: the open file's name (or `new`) and the card's editor generation. */
export function editorKey(opened: Opened, editorGeneration: number): string {
  return `${opened?.kind === 'file' ? opened.file.name : 'new'}#${editorGeneration}`
}

type BusyAction = 'create' | 'save' | 'delete'

const BUSY_LABEL: Record<BusyAction, string> = { create: 'Creating…', save: 'Saving…', delete: 'Deleting…' }

function KnowledgeCard({ base, names }: { base: KnowledgeBaseRef; names: string[] | null }) {
  const { knowledgeTarget } = useAppState()
  const card = useRef<HTMLDivElement>(null)
  const [opened, setOpened] = useState<Opened>(null)
  const [dirty, setDirty] = useState(false)
  const [note, setNote] = useState<Note | null>(null)
  const [editorGeneration, setEditorGeneration] = useState(0)
  const openName = opened?.kind === 'file' ? opened.file.name : null

  const mayDropDraft = () =>
    !dirty || window.confirm(openName ? `Drop your unsaved changes to ${openName}?` : 'Drop the new file you have not created?')

  const replaceEditor = (next: Opened, nextNote: Note | null = null) => {
    setOpened(next)
    setDirty(false)
    setNote(nextNote)
    // bumping the generation changes the editor's key, so React mounts a fresh editor with the content just read
    setEditorGeneration((n) => n + 1)
  }

  const open = async (name: string) => {
    if (!mayDropDraft()) return
    try {
      // read on every click, the open file included: a session or a pull may have changed it since
      replaceEditor({ kind: 'file', file: await api.knowledgeFile(base.id, name) })
    } catch (err) {
      // a file deleted since the link was written: the server's message says so
      replaceEditor(null, { ok: false, text: errorMessage(err) })
    }
  }

  // a knowledge file's link (a line on a task, AgentHub's comment, the page "Memory flushes") names this card
  useEffect(() => {
    if (!knowledgeTarget || knowledgeTarget.base !== base.id) return
    clearKnowledgeTarget()
    card.current?.scrollIntoView({ block: 'start', behavior: 'smooth' })
    void open(knowledgeTarget.name)
    // `open` is a new function on every render; the target alone decides when this runs
  }, [knowledgeTarget, base.id])

  return (
    <Card>
      <div
        ref={card}
        role="group"
        aria-label={`Knowledge base of ${base.name}`}
        style={{ display: 'flex', flexDirection: 'column', gap: 10, scrollMarginTop: 16 }}
      >
        <h3 style={{ margin: 0, display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 8, fontSize: 14, fontWeight: 600 }}>
          {base.user && <Avatar user={base.user} size={26} ring="none" />}
          {base.name}
          {base.user ? (
            <span style={{ color: color.muted, fontWeight: 400, fontFamily: font.mono, fontSize: 12 }}>@{base.user.handle}</span>
          ) : (
            <span style={{ color: color.muted, fontWeight: 400, fontSize: 13 }}>Loaded into every task of every AI user.</span>
          )}
        </h3>
        {names === null ? (
          <p style={mutedLine}>Loading…</p>
        ) : names.length === 0 ? (
          <p style={mutedLine}>No files yet.</p>
        ) : (
          <ul className="ah-file-list" style={{ display: 'flex', flexWrap: 'wrap', gap: 8, margin: 0, padding: 0, listStyle: 'none' }}>
            {names.map((name) => (
              <li key={name}>
                <Button
                  kind={name === openName ? 'primary' : 'outline'}
                  compact
                  className="ah-file-name"
                  aria-pressed={name === openName}
                  onClick={() => void open(name)}
                  style={{ fontFamily: font.mono, fontWeight: 500 }}
                >
                  {name}
                </Button>
              </li>
            ))}
          </ul>
        )}
        {opened?.kind !== 'new' && (
          <div>
            <Button kind="ghost" compact onClick={() => mayDropDraft() && replaceEditor({ kind: 'new' })}>
              New file
            </Button>
          </div>
        )}
        {opened !== null && (
          <KnowledgeFileEditor
            key={editorKey(opened, editorGeneration)}
            base={base}
            file={opened.kind === 'file' ? opened.file : null}
            note={note}
            onNote={setNote}
            onDirtyChange={setDirty}
            onWritten={(written, writtenNote) => replaceEditor(written ? { kind: 'file', file: written } : null, writtenNote)}
            onClose={() => mayDropDraft() && replaceEditor(null)}
          />
        )}
        {opened === null && note && <StatusNote note={note} />}
      </div>
    </Card>
  )
}

export function KnowledgeFileEditor({
  base,
  file,
  note,
  onNote,
  onDirtyChange,
  onWritten,
  onClose,
}: {
  base: KnowledgeBaseRef
  /** The open file; null while creating a new one. */
  file: KnowledgeFile | null
  note: Note | null
  /** Sets the status line: null when Pablo edits the name or the content, the message when a write fails. */
  onNote: (note: Note | null) => void
  onDirtyChange: (dirty: boolean) => void
  /** A create, save or delete succeeded: the file to show now (null after a delete) and its note. */
  onWritten: (file: KnowledgeFile | null, note: Note) => void
  onClose: () => void
}) {
  const [name, setName] = useState('')
  const [draft, setDraft] = useState(file?.content ?? '')
  const [busy, setBusy] = useState<BusyAction | null>(null)
  const dirty = file ? draft !== file.content : name !== '' || draft !== ''

  useEffect(() => onDirtyChange(dirty), [dirty, onDirtyChange])

  const write = async (action: BusyAction, request: () => Promise<KnowledgeFile | KnowledgeDeletion>, done: string) => {
    setBusy(action)
    try {
      const result = await request()
      onWritten('deleted' in result ? null : result, noteOf(result, done))
      void loadKnowledge()
    } catch (err) {
      onNote({ ok: false, text: errorMessage(err) })
    } finally {
      setBusy(null)
    }
  }

  const create = () =>
    write('create', () => api.createKnowledgeFile(base.id, name.trim(), draft), `Created. ${REACHES_NEW_TASKS}`)

  const save = (current: KnowledgeFile) =>
    write('save', () => api.saveKnowledgeFile(base.id, current.name, draft), `Saved. ${REACHES_NEW_TASKS}`)

  const remove = (current: KnowledgeFile) => {
    if (!window.confirm(`Delete ${current.name} from the knowledge base of ${base.name}?`)) return
    void write('delete', () => api.deleteKnowledgeFile(base.id, current.name), 'Deleted. Tasks already started keep it.')
  }

  const nameId = `knowledge-${base.id}-name`
  const contentId = `knowledge-${base.id}-content`
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 8, paddingTop: 10, borderTop: `1px solid ${color.line}` }}>
      {file ? (
        <label htmlFor={contentId} style={{ fontFamily: font.mono, fontSize: 13, fontWeight: 600 }}>
          {file.name}
        </label>
      ) : (
        <>
          <FieldLabel htmlFor={nameId}>File name</FieldLabel>
          <input
            id={nameId}
            value={name}
            placeholder="name.md"
            disabled={busy !== null}
            onChange={(e) => {
              setName(e.target.value)
              onNote(null)
            }}
            style={{ ...input, fontFamily: font.mono, fontSize: 13 }}
          />
          <FieldLabel htmlFor={contentId}>Content</FieldLabel>
        </>
      )}
      <textarea
        id={contentId}
        rows={8}
        value={draft}
        disabled={busy !== null}
        onChange={(e) => {
          setDraft(e.target.value)
          onNote(null)
        }}
        style={{ ...textarea, fontFamily: font.mono, fontSize: 13, lineHeight: '19px' }}
      />
      <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 10 }}>
        {file ? (
          <>
            <Button kind="primary" onClick={() => void save(file)} disabled={busy !== null || !dirty}>
              {busy === 'save' ? BUSY_LABEL.save : 'Save'}
            </Button>
            {dirty && busy === null && (
              <Button kind="ghost" onClick={() => setDraft(file.content)}>
                Discard changes
              </Button>
            )}
          </>
        ) : (
          <Button kind="primary" onClick={() => void create()} disabled={busy !== null || !name.trim()}>
            {busy === 'create' ? BUSY_LABEL.create : 'Create'}
          </Button>
        )}
        <Button kind="outline" onClick={onClose} disabled={busy !== null}>
          Close
        </Button>
        {file && (
          <Button kind="danger" onClick={() => remove(file)} disabled={busy !== null}>
            {busy === 'delete' ? BUSY_LABEL.delete : 'Delete'}
          </Button>
        )}
        {note && <StatusNote note={note} />}
      </div>
    </div>
  )
}

function StatusNote({ note }: { note: Note }) {
  return (
    <span role="status" style={{ fontSize: 13, color: note.ok ? color.muted : color.errorInk, overflowWrap: 'anywhere' }}>
      {note.text}
    </span>
  )
}
