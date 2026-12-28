/// <reference types="node" />
// Renders every view from answers shaped like the API contract, through the store's own
// loaders, to catch render errors and check the labels the UI must show.

import { readFileSync } from 'node:fs'
import { renderToStaticMarkup } from 'react-dom/server'
import { beforeAll, describe, expect, it, vi } from 'vitest'
import ActivityPage from './ActivityPage'
import AddTicketForm, { NewProjectFields } from './AddTicketForm'
import App, { UsagePanel } from './App'
import Board, { ArchivedTickets } from './Board'
import DescriptionField from './DescriptionField'
import { KnowledgeFileEditor, editorKey } from './KnowledgeBases'
import NewTaskForm from './NewTaskForm'
import SettingsPage from './SettingsPage'
import TaskDialog from './TaskDialog'
import TasksPage from './TasksPage'
import TicketDialog from './TicketDialog'
import MemoryFlushesPage from './MemoryFlushesPage'
import type {
  ActivityList,
  Bootstrap,
  ChatEvent,
  Comment,
  FlushList,
  FlushSession,
  GithubStatus,
  Task,
  TaskDetail,
  TaskLink,
  Ticket,
  TicketDetail,
} from './api'
import {
  getState,
  loadActivity,
  loadBoot,
  loadKnowledge,
  loadMemoryFlushes,
  loadTaskDetail,
  loadTasks,
  loadTicketDetail,
  loadTickets,
  openMemoryFlushes,
  openTask,
  openTicket,
  refresh,
  setTab,
} from './store'
import { CreatorBadge } from './ui'
import type { Dictation } from './voice'

const NOW = Date.now()
const RESETS = Math.floor(NOW / 1000) + 4 * 86400

const boot: Bootstrap = {
  users: [
    { id: 'pablo', name: 'Pablo', kind: 'human', handle: 'Pablo', initials: 'PA', color: '#161A22', prompt: '' },
    { id: 'data_scientist', name: 'Data Scientist', kind: 'ai', handle: 'DataScientist', initials: 'DS', color: '#7A3FB5', prompt: 'You are the data scientist.' },
    { id: 'engineer', name: 'Engineer', kind: 'ai', handle: 'Engineer', initials: 'EN', color: '#0F7B6C', prompt: 'You are the engineer.' },
    { id: 'devops', name: 'DevOps', kind: 'ai', handle: 'DevOps', initials: 'DO', color: '#B4531A', prompt: 'You are DevOps.' },
  ],
  stages: [
    { id: 'backlog', name: 'Backlog' },
    { id: 'todo', name: 'To do' },
    { id: 'in_progress', name: 'In progress' },
    { id: 'in_review', name: 'In review' },
    { id: 'done', name: 'Done' },
  ],
  models: ['fable', 'opus', 'sonnet', 'haiku'],
  default_model: 'opus',
  // the flush model differs from the default model, so a test can tell the two selects apart
  memory_flush: true,
  memory_flush_model: 'haiku',
  memory_flush_usage: {
    last_7_days: { sessions: 3, tokens: 6100, facts_added: 2 },
    all_time: { sessions: 5, tokens: 9800, facts_added: 4 },
  },
  projects: [{ name: 'AgentHub', default_base: 'main', repo: 'git@github.com:owner/AgentHub.git', ready: true }],
  login: { logged_in: true, method: 'claude.ai', subscription: 'max', expires_at: null, detail: 'ok' },
  github: { can_create: true, reason: null },
  usage: [
    { limit: 'seven_day', used: 0.22, resets_at: RESETS, reached: false, read_at: new Date(NOW - 5 * 60_000).toISOString() },
    {
      limit: 'seven_day_overage_included',
      used: 0.37,
      resets_at: RESETS,
      reached: false,
      read_at: new Date(NOW - 2 * 3_600_000).toISOString(),
    },
  ],
  server_time: new Date(NOW).toISOString(),
}

function task(over: Partial<Task>): Task {
  return {
    id: 1,
    ticket_id: 1,
    ticket_key: 'AH-1',
    ticket_title: 'Add retries',
    ai_user_id: 'engineer',
    origin: 'assignment',
    title: 'Retry the webhook sender',
    display_title: 'Retry the webhook sender',
    title_source: 'ai',
    model: 'opus',
    status: 'running',
    status_reason: null,
    open: true,
    running_ms: 42_000,
    running_since: NOW - 1000,
    session_tokens: 12_345,
    harness_tokens: 3000,
    memory_flush_tokens: 1200,
    harness_runs: [{ run_id: 'retries_1', status: 'running', pending_kind: null, tokens: 3000 }],
    parent: null,
    children: [],
    waiting_on: null,
    created_at: '2026-11-23T10:00:00Z',
    updated_at: '2026-11-23T10:05:00Z',
    ...over,
  }
}

const link = (t: Task): TaskLink => ({
  id: t.id,
  ai_user_id: t.ai_user_id,
  title: t.title,
  display_title: t.display_title,
  status: t.status,
  waiting_on: t.waiting_on,
})

// Task 6 is a child of task 3: DevOps works for the Engineer and waits on its answer.
const parentTask = task({ id: 3 })
const childTask = task({
  id: 6,
  ai_user_id: 'devops',
  origin: 'ai_user',
  title: 'Profile the retry queue',
  display_title: 'Profile the retry queue',
  status: 'waiting_on_user',
  running_since: null,
  harness_runs: [],
  parent: link(parentTask),
  waiting_on: { task_id: 3, ai_user_id: 'engineer' },
})
parentTask.children = [link(childTask)]

const tasks: Task[] = [
  parentTask,
  task({ id: 4, ai_user_id: 'devops', status: 'archived', title: null, display_title: 'Check the deploy', running_since: null, session_tokens: 950, harness_tokens: 0, harness_runs: [] }),
  task({ id: 5, ticket_id: null, ticket_key: null, ticket_title: null, origin: 'manual', ai_user_id: 'data_scientist', status: 'waiting_on_user', running_since: null, status_reason: 'Not logged in' }),
  childTask,
]

const ticket: Ticket = {
  id: 1,
  key: 'AH-1',
  title: 'Add retries',
  description: 'Retry failed deliveries. See https://example.com/spec',
  stage: 'in_progress',
  position: 1,
  assignee_id: 'engineer',
  model: 'opus',
  project: 'AgentHub',
  labels: [],
  comment_count: 3,
  task_status: 'running',
  task_waiting_on: null,
  created_by_id: 'pablo',
  created_by_task_id: null,
  created_at: '2026-11-23T10:00:00Z',
  updated_at: '2026-11-23T10:05:00Z',
  done_at: null,
  archived_at: null,
}

const plain = { child_task: null, in_activity: 1, kind: 'comment' as const }
const comments: Comment[] = [
  { id: 10, ticket_id: 1, author_id: 'pablo', body: 'Please look, @Engineer and @DevOps', task_id: null, reply_to_id: null, created_at: '2026-11-23T10:01:00Z', delivered_to: [{ task_id: 3, ai_user_id: 'engineer' }], started: [{ task_id: 4, ai_user_id: 'devops' }], ...plain },
  { id: 11, ticket_id: 1, author_id: 'engineer', body: 'Done, see [the report](/reports/3/report.html)', task_id: 3, reply_to_id: null, created_at: '2026-11-23T10:02:00Z', delivered_to: [], started: [], ...plain },
  { id: 12, ticket_id: 1, author_id: 'pablo', body: 'Thanks', task_id: null, reply_to_id: 11, created_at: '2026-11-23T10:03:00Z', delivered_to: [], started: [], ...plain },
  { id: 13, ticket_id: 1, author_id: 'engineer', body: 'Created a task for DevOps:\n\n> Profile the retry queue', task_id: 3, reply_to_id: null, created_at: '2026-11-23T10:04:00Z', delivered_to: [], started: [], child_task: link(childTask), in_activity: 1, kind: 'comment' },
]

const ticketDetail: TicketDetail = {
  ...ticket,
  comments,
  tasks: [tasks[0], tasks[1], childTask],
  session_tokens: 13_295,
  harness_tokens: 3000,
  memory_flush_tokens: 3600,
  project_info: boot.projects[0],
}

const line = (id: number, kind: ChatEvent['kind'], text: string, over: Partial<ChatEvent> = {}): ChatEvent => ({
  id,
  kind,
  text,
  created_at: `2026-11-23T10:00:0${id}Z`,
  comment_id: null,
  queued: false,
  from_task: null,
  ...over,
})

const taskDetail: TaskDetail = {
  ...tasks[0],
  events: [
    line(1, 'notice', 'Ticket AH-1: Add retries'),
    line(2, 'tool', 'Read src/sender.py'),
    line(3, 'assistant', 'Looking at the sender.'),
    line(4, 'reply', 'Done: **retries** added.'),
    line(5, 'user', 'Also cap the delay', { queued: true }),
    line(6, 'system', 'Stopped by Pablo'),
    line(7, 'error', 'usage limit'),
    line(8, 'ai_user', 'Which queue do you mean?', { from_task: { task_id: 6, ai_user_id: 'devops' } }),
  ],
}

const childDetail: TaskDetail = {
  ...childTask,
  events: [
    line(1, 'ai_user', 'Profile the retry queue', { from_task: { task_id: 3, ai_user_id: 'engineer' } }),
    line(2, 'reply', 'Which queue do you mean?'),
  ],
}

const answers: Record<string, unknown> = {
  'GET /api/bootstrap': boot,
  'GET /api/tickets': { tickets: [ticket] },
  'GET /api/tickets/1': ticketDetail,
  'GET /api/tasks?status=all': { tasks },
  'GET /api/tasks/3': taskDetail,
  'GET /api/tasks/6': childDetail,
  'GET /api/activity': {
    items: [{ comment: comments[1], ticket: { id: 1, key: 'AH-1', title: 'Add retries' }, ai_user_id: 'engineer', task_id: 3 }],
    unseen: 2,
  },
  'GET /api/knowledge': {
    knowledge: { data_scientist: ['methods.md'], engineer: [], devops: ['sudo.md', 'server_work.md'], shared: ['learned_reports.md'] },
  },
}

const calls: Array<{ method: string; url: string; contentType: string | null }> = []

beforeAll(async () => {
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET'
    const headers = (init?.headers ?? {}) as Record<string, string>
    calls.push({ method, url, contentType: headers['Content-Type'] ?? null })
    const body = answers[`${method} ${url}`]
    if (body === undefined) return new Response(JSON.stringify({ message: 'not found' }), { status: 404 })
    return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } })
  })
  await Promise.all([loadBoot(), loadTickets(), loadTasks(), loadActivity()])
})

const text = (html: string) =>
  html
    .replace(/<[^>]+>/g, ' ')
    .replace(/&quot;/g, '"')
    .replace(/&#x27;/g, "'")
    .replace(/&amp;/g, '&')
    .replace(/\s+/g, ' ')

/** The text of inline buttons runs on with the text around them, as on the screen. */
const shown = (html: string) => text(html.replace(/<\/?button[^>]*>/g, ''))

/** The labels of the buttons in a piece of markup. */
const buttons = (html: string) => (html.match(/<button[^>]*>[^<]*<\/button>/g) ?? []).map((b) => text(b).trim())

/** The highlighted blocks of AgentHub's lines and comments about knowledge base changes. */
const notes = (html: string): string[] => html.match(/<div data-knowledge-note="true"[\s\S]*?<\/div>/g) ?? []

/** The header's text, as the page shows it. */
const headerText = () => text(/<header[\s\S]*?<\/header>/.exec(renderToStaticMarkup(<App />))?.[0] ?? '')

/** Serve and load a bootstrap that differs from the fixture in `over`. */
async function applyBoot(over: Partial<Bootstrap>): Promise<void> {
  answers['GET /api/bootstrap'] = { ...boot, ...over }
  await loadBoot()
}

describe('views rendered from contract-shaped data', () => {
  it('loads every list through relative URLs', () => {
    expect(getState().boot?.users).toHaveLength(4)
    expect(getState().tickets).toHaveLength(1)
    expect(getState().tasks).toHaveLength(4)
    expect(getState().unseen).toBe(2)
    expect(calls.every((c) => c.url.startsWith('/api/'))).toBe(true)
  })

  it('shows the header with brand, tabs, counters and Settings', () => {
    const page = text(renderToStaticMarkup(<App />))
    expect(page).toContain('AgentHub')
    expect(page).toMatch(/Board/)
    expect(page).toMatch(/Tasks 1/) // one task waiting on user
    expect(page).toMatch(/Activity 2/) // two unseen AI comments
    expect(page).toContain('Settings')
    expect(page).toContain('Usage left')
    expect(page).toMatch(/Week\s+78%.*Fable week\s+63%/)
    expect(page).toMatch(/Week\s+78%\s+resets\s.+?·\s+read\s+5 min ago/)
    expect(page).toMatch(/Fable week\s+63%\s+resets\s.+?·\s+read\s+2 h ago/)
  })

  it('shows in the header that the usage left is not known when no figure is', async () => {
    try {
      await applyBoot({ usage: [] })
      const header = headerText()
      expect(header).toContain('Usage left: not known')
      expect(header).not.toContain('%')
      expect(header).not.toContain('resets')
    } finally {
      await applyBoot({})
    }
  })

  it('shows a reached limit in the header before the weekly figures', async () => {
    const fiveHour = { limit: 'five_hour', used: null, resets_at: RESETS - 86400, reached: true, read_at: new Date(NOW).toISOString() }
    try {
      await applyBoot({ usage: [...boot.usage, fiveHour] })
      expect(headerText()).toMatch(/5 h limit reached\s+resets\s.+?·\s+read\s+just now.*Week\s+78%/)
    } finally {
      await applyBoot({})
    }
  })

  it('reloads the figures when the server publishes topic usage', async () => {
    const newer = [{ ...boot.usage[0], used: 0.24, read_at: new Date(NOW).toISOString() }]
    try {
      answers['GET /api/bootstrap'] = { ...boot, usage: newer }
      refresh('usage')
      await vi.waitFor(() => expect(getState().boot?.usage).toEqual(newer))
      expect(headerText()).toMatch(/Week\s+76%/)
    } finally {
      await applyBoot({})
    }
  })

  it('shows the board columns and the card', () => {
    const page = text(renderToStaticMarkup(<Board />))
    for (const name of ['Backlog', 'To do', 'In progress', 'In review', 'Done']) expect(page).toContain(name)
    expect(page).toContain('AgentHub board')
    expect(page).toContain('AH-1')
    expect(page).toContain('Running')
    expect(page).toContain('Add a card')
    expect(page).not.toContain('Payments API')
  })

  it('shows the Tasks page with filters, counts, timer and Stop', () => {
    const page = text(renderToStaticMarkup(<TasksPage />))
    for (const f of ['All', 'Running', 'Waiting on user', 'Done', 'Archived', 'New task']) expect(page).toContain(f)
    expect(page).toContain('12.3k session')
    expect(page).toContain('3k harness')
    expect(page).toContain('Stop')
    expect(page).toMatch(/0:4[2-4]/)
    expect(page).not.toContain('Check the deploy') // archived: only under its filter
    expect(page).toContain('Not logged in') // status_reason of the waiting task
  })

  it('shows the ticket dialog with delivery lines, totals and the Tasks block', async () => {
    openTicket(1)
    await loadTicketDetail()
    const html = renderToStaticMarkup(<TicketDialog />)
    const page = text(html)
    expect(page).toContain('Sent to Engineer · Started a task for DevOps')
    expect(page).toContain('Sent to no task')
    expect(page).toContain('13.3k session')
    expect(page).toContain('Check the deploy') // archived task listed in the ticket
    expect(page).toContain('git@github.com:owner/AgentHub.git')
    expect(page).toContain('Tag someone')
    expect(html).toContain('class="ah-mention"')
    expect(html).toContain('href="https://example.com/spec" target="_blank"')
  })

  it('shows the task dialog with every kind of chat line', async () => {
    openTask(3)
    await loadTaskDetail()
    const html = renderToStaticMarkup(<TaskDialog />)
    const page = text(html)
    for (const s of ['Stop', 'View ticket', 'queued', 'Stopped by Pablo', 'usage limit', 'Read src/sender.py', 'retries_1']) {
      expect(page).toContain(s)
    }
    expect(html).toContain('<strong>retries</strong>')
    expect(page).not.toContain('Archive')
  })

  it('shows the Activity entries with a reply box, and Settings', () => {
    const activity = text(renderToStaticMarkup(<ActivityPage />))
    expect(activity).toContain('AH-1')
    expect(activity).toContain('Tag someone')
    expect(activity).toContain('Post')
    const settings = text(renderToStaticMarkup(<SettingsPage />))
    expect(settings).toContain('You are the engineer.')
    expect(settings).toContain('Logged in')
  })
})

describe('knowledge bases in Settings', () => {
  const file = { user_id: 'devops', name: 'sudo.md', content: 'Ask Pablo before each sudo command.' }

  it('lists the files of each AI user\'s knowledge base and of the shared one, and none for Pablo', async () => {
    await loadKnowledge()
    const html = renderToStaticMarkup(<SettingsPage />)
    const page = text(html)
    expect(page).toContain('Knowledge bases')
    for (const name of ['methods.md', 'sudo.md', 'server_work.md', 'No files yet.', 'learned_reports.md']) expect(page).toContain(name)
    const cards = html.match(/aria-label="Knowledge base of [^"]*"/g) ?? []
    expect(cards).toEqual([
      'aria-label="Knowledge base of Data Scientist"',
      'aria-label="Knowledge base of Engineer"',
      'aria-label="Knowledge base of DevOps"',
      'aria-label="Knowledge base of Shared"',
    ])
    expect(page).toContain('Shared Loaded into every task of every AI user.')
    expect(page).toContain("the AI users' role prompts and knowledge bases, and the Claude login")
    expect(page).toContain("The other AI users see it as this AI user's role")
  })

  const editor = (props: Partial<Parameters<typeof KnowledgeFileEditor>[0]>) =>
    renderToStaticMarkup(
      <KnowledgeFileEditor
        base={{ id: 'devops', name: 'DevOps' }}
        file={file}
        note={null}
        onNote={() => {}}
        onDirtyChange={() => {}}
        onWritten={() => {}}
        onClose={() => {}}
        {...props}
      />,
    )

  it('opens a file in an 8-line editor with Save, Close and Delete', () => {
    const html = editor({})
    expect(html).toMatch(/<textarea[^>]*rows="8"[^>]*>Ask Pablo before each sudo command.<\/textarea>/)
    const page = text(html)
    for (const s of ['sudo.md', 'Save', 'Close', 'Delete']) expect(page).toContain(s)
    expect(page).not.toContain('Create')
  })

  it('opens a new file with a name field and Create', () => {
    const html = editor({ file: null })
    expect(html).toContain('placeholder="name.md"')
    const page = text(html)
    for (const s of ['File name', 'Content', 'Create', 'Close']) expect(page).toContain(s)
    expect(page).not.toContain('Delete')
  })

  it('shows that a change was saved but not pushed', () => {
    const warning = 'The change is saved in the private folder, but was not pushed: remote refused'
    const html = editor({ note: { ok: false, text: warning } })
    expect(html).toMatch(/role="status"[^>]*>The change is saved in the private folder, but was not pushed: remote refused</)
  })

  it('mounts a fresh editor on every read, also of the file already open', () => {
    // AC2: clicking the open file again re-reads it, and the new key drops the old draft
    const opened = { kind: 'file', file } as const
    expect(editorKey(opened, 1)).not.toBe(editorKey(opened, 2))
    expect(editorKey({ kind: 'new' }, 3)).toBe(editorKey(null, 3))
  })
})

describe('parent and child tasks', () => {
  it('shows a child task waiting on its parent, and the parent with its children, on the Tasks page', () => {
    const page = text(renderToStaticMarkup(<TasksPage />))
    expect(page).toContain(`AH-1 · DevOps · child of Engineer's task "Retry the webhook sender"`)
    expect(page).toContain('Waiting on Engineer Profile the retry queue') // the child's own pill
    expect(page).toContain('Child tasks Waiting on Engineer DevOps') // the parent's row
    // waiting on an AI user: under All only, not under Running or Waiting on user
    expect(page).toMatch(/All 3 /)
    expect(page).toMatch(/Running 1 /)
    expect(page).toMatch(/Waiting on user 1 /)
  })

  it('leaves a task waiting on an AI user out of the header count and shows it on the card', async () => {
    expect(headerText()).toMatch(/Tasks 1(?!\d)/)
    const saved = answers['GET /api/tickets']
    try {
      answers['GET /api/tickets'] = { tickets: [{ ...ticket, task_status: 'waiting_on_user', task_waiting_on: 'engineer' }] }
      await loadTickets()
      const card = text(renderToStaticMarkup(<Board />))
      expect(card).toContain('Waiting on Engineer')
      expect(card).not.toContain('Waiting on user')
    } finally {
      answers['GET /api/tickets'] = saved
      await loadTickets()
    }
  })

  it('lists the children in the parent task dialog and an AI user message as theirs', async () => {
    openTask(3)
    await loadTaskDetail()
    const page = text(renderToStaticMarkup(<TaskDialog />))
    expect(page).toContain('Child tasks Waiting on Engineer DevOps · Profile the retry queue')
    expect(page).toContain('DevOps · task 6')
    expect(page).toContain('Which queue do you mean?')
    expect(page).not.toContain('Child of')
  })

  it('shows the parent in the child task dialog and waits on the asker by name', async () => {
    openTask(6)
    await loadTaskDetail()
    const page = text(renderToStaticMarkup(<TaskDialog />))
    expect(page).toContain('Waiting on Engineer AH-1 · DevOps')
    expect(page).toContain('Child of Engineer · Retry the webhook sender')
    expect(page).toContain('Engineer · task 3')
    expect(page).toContain('waiting for Engineer')
    expect(page).not.toContain('waiting for your reply')
  })

  it('shows the child in the ticket dialog Tasks block and under the comment that announces it', async () => {
    openTicket(1)
    await loadTicketDetail()
    const page = text(renderToStaticMarkup(<TicketDialog />))
    expect(page).toContain("Child of Engineer's task")
    expect(page).toContain("Created a task for DevOps: Profile the retry queue Waiting on Engineer Open DevOps's task Open task")
  })

  it('shows a new status of the child everywhere after the tasks topic, without a new mount', async () => {
    const keys = ['GET /api/tasks?status=all', 'GET /api/tasks/3', 'GET /api/tasks/6', 'GET /api/tickets/1']
    const saved = keys.map((k) => answers[k])
    const done = { ...childTask, status: 'done' as const, waiting_on: null }
    const doneLink = link(done)
    const parentNow = { ...parentTask, children: [doneLink] }
    try {
      answers['GET /api/tasks?status=all'] = { tasks: [parentNow, tasks[1], tasks[2], done] }
      answers['GET /api/tasks/3'] = { ...taskDetail, children: [doneLink] }
      answers['GET /api/tasks/6'] = { ...childDetail, ...done }
      answers['GET /api/tickets/1'] = {
        ...ticketDetail,
        tasks: [parentNow, tasks[1], done],
        comments: comments.map((c) => (c.child_task ? { ...c, child_task: doneLink } : c)),
      }
      openTicket(1)
      openTask(3)
      refresh('tasks')
      await vi.waitFor(() => {
        expect(getState().taskDetail?.children[0]?.status).toBe('done')
        expect(getState().ticketDetail?.tasks[2]?.status).toBe('done')
        expect(getState().tasks.find((t) => t.id === 6)?.status).toBe('done')
      })
      expect(text(renderToStaticMarkup(<TaskDialog />))).toContain('Child tasks Done DevOps · Profile the retry queue')
      expect(text(renderToStaticMarkup(<TasksPage />))).toContain('Child tasks Done DevOps')
      const ticketPage = text(renderToStaticMarkup(<TicketDialog />))
      expect(ticketPage).toContain("Profile the retry queue Done Open DevOps's task")
      expect(ticketPage).not.toContain('Waiting on Engineer')
    } finally {
      keys.forEach((k, i) => (answers[k] = saved[i]))
      await Promise.all([loadTasks(), loadTaskDetail(), loadTicketDetail()])
    }
  })
})

describe('who created a ticket', () => {
  // AH-2 was filed by the Data Scientist's task 16; the fixture ticket AH-1 is Pablo's.
  const filed: Ticket = { ...ticket, id: 2, key: 'AH-2', title: 'Cache finding', created_by_id: 'data_scientist', created_by_task_id: 16 }

  /** The dialog's "Created by …" line, as markup. */
  const createdByLine = (html: string) => /<p[^>]*>Created by[\s\S]*?<\/p>/.exec(html)?.[0] ?? ''

  async function withFiledTicket(check: () => Promise<void> | void) {
    const saved = answers['GET /api/tickets']
    try {
      answers['GET /api/tickets'] = { tickets: [ticket, filed] }
      answers['GET /api/tickets/2'] = { ...ticketDetail, ...filed, comments: [], tasks: [] }
      await loadTickets()
      await check()
    } finally {
      answers['GET /api/tickets'] = saved
      delete answers['GET /api/tickets/2']
      await loadTickets()
    }
  }

  it("shows AI and the creator's initials on an AI user's card, beside the assignee's avatar", async () => {
    // AC16: the chip's text is checked in the raw markup, where a missing space between "AI" and "DS" would show
    await withFiledTicket(() => {
      const html = renderToStaticMarkup(<Board />)
      expect(html).toContain('aria-label="Created by Data Scientist"')
      expect(html).toContain('>AI DS</span>')
      expect(html.match(/aria-label="Engineer"/g)).toHaveLength(2) // both cards keep the assignee's avatar
    })
  })

  it("shows Human, without initials, on Pablo's card", () => {
    // AC17
    const badge = renderToStaticMarkup(<CreatorBadge user={boot.users[0]} />)
    expect(badge).toContain('aria-label="Created by Pablo"')
    expect(text(badge).trim()).toBe('Human')
    const html = renderToStaticMarkup(<Board />)
    expect(html).toContain('aria-label="Created by Pablo"')
    expect(text(html)).toContain('Human')
    expect(html).not.toContain('>AI ')
  })

  it("names the AI user and its task in the dialog, the task as a button", async () => {
    // AC14: static markup has no click events, so only the button is checked
    await withFiledTicket(async () => {
      openTicket(2)
      await loadTicketDetail()
      const line = createdByLine(renderToStaticMarkup(<TicketDialog />))
      expect(text(line).trim()).toBe('Created by Data Scientist from task 16')
      expect(line).toMatch(/<button[^>]*>task 16<\/button>/)
    })
  })

  it("says Created by Pablo in the dialog of his ticket, with no task", async () => {
    // AC15
    openTicket(1)
    await loadTicketDetail()
    const line = createdByLine(renderToStaticMarkup(<TicketDialog />))
    expect(text(line).trim()).toBe('Created by Pablo')
    expect(line).not.toContain('<button')
  })
})

describe('the ticket archive', () => {
  // AH-2 was archived two days ago and AH-3 an hour ago; the fixture ticket AH-1 is on the board.
  const older: Ticket = { ...ticket, id: 2, key: 'AH-2', title: 'Old cleanup', stage: 'archived', archived_at: new Date(NOW - 2 * 86_400_000).toISOString() }
  const newer: Ticket = { ...ticket, id: 3, key: 'AH-3', title: 'Recent cleanup', stage: 'archived', archived_at: new Date(NOW - 3_600_000).toISOString() }

  /** The labels of the pressed buttons in a piece of markup. */
  const pressed = (html: string) =>
    (html.match(/<button[^>]*aria-pressed="true"[^>]*>[^<]*<\/button>/g) ?? []).map((b) => text(b).trim())

  async function withArchived(check: () => Promise<void> | void) {
    const saved = answers['GET /api/tickets']
    try {
      answers['GET /api/tickets'] = { tickets: [ticket, older, newer] }
      answers['GET /api/tickets/3'] = { ...ticketDetail, ...newer }
      await loadTickets()
      await check()
    } finally {
      answers['GET /api/tickets'] = saved
      delete answers['GET /api/tickets/3']
      await loadTickets()
    }
  }

  it('leaves archived tickets out of the columns and the count, and counts them on the Archived button', async () => {
    // AC7
    await withArchived(() => {
      const html = renderToStaticMarkup(<Board />)
      const page = text(html)
      expect(page).toContain('1 card across 5 stages')
      expect(page).toContain('Add retries')
      expect(page).not.toContain('Old cleanup')
      expect(page).not.toContain('Recent cleanup')
      expect(html).toMatch(/<button[^>]*aria-pressed="false"[^>]*>Archived<span[^>]*>2<\/span><\/button>/)
    })
  })

  it('lists the archived tickets only, newest first, each with its archive time and no "Add a card"', () => {
    // AC8
    const page = text(renderToStaticMarkup(<ArchivedTickets tickets={[ticket, older, newer]} users={boot.users} />))
    expect(page).toContain('Recent cleanup')
    expect(page.indexOf('Recent cleanup')).toBeLessThan(page.indexOf('Old cleanup'))
    expect(page).toContain('Archived 1 h ago')
    expect(page).not.toContain('Add retries')
    expect(page).not.toContain('Add a card')
  })

  it('says how a ticket gets into the archive when it is empty', () => {
    const page = text(renderToStaticMarkup(<ArchivedTickets tickets={[ticket]} users={boot.users} />))
    expect(page).toContain('No archived tickets. A ticket moves here 7 days after it enters Done')
  })

  it('names an archived ticket in its dialog, with no stage pressed and no Archive button, and shows all of it', async () => {
    // AC8, AC10: a stage button moves the ticket back
    await withArchived(async () => {
      openTicket(3)
      await loadTicketDetail()
      const html = renderToStaticMarkup(<TicketDialog />)
      const page = text(html)
      expect(html).toMatch(/>AH-3<\/span><span[^>]*>Archived<\/span>/)
      expect(page).toContain('Archived 1 h ago. Pick a stage to move it back to the board.')
      expect(pressed(html)).toEqual([])
      for (const name of ['Backlog', 'To do', 'In progress', 'In review', 'Done']) expect(buttons(html)).toContain(name)
      expect(buttons(html)).not.toContain('Archive')
      expect(page).toContain('Retry failed deliveries.')
      expect(page).toContain('4 comments')
      expect(page).toContain('Check the deploy') // the Tasks block
    })
  })

  it('offers Archive in the dialog of a ticket on the board', async () => {
    // AC6
    openTicket(1)
    await loadTicketDetail()
    const html = renderToStaticMarkup(<TicketDialog />)
    expect(pressed(html)).toEqual(['In progress'])
    expect(buttons(html)).toContain('Archive')
    expect(text(html)).not.toContain('Pick a stage to move it back')
  })
})

describe('voice input controls', () => {
  const fields = async () => {
    openTicket(1)
    await loadTicketDetail()
    openTask(3)
    await loadTaskDetail()
    return [
      renderToStaticMarkup(<TicketDialog />),
      renderToStaticMarkup(<ActivityPage />),
      renderToStaticMarkup(<TaskDialog />),
      renderToStaticMarkup(<AddTicketForm stageId="backlog" onClose={() => {}} />),
      renderToStaticMarkup(<NewTaskForm onClose={() => {}} />),
    ]
  }

  it('shows a microphone control at each field when the browser offers speech recognition', async () => {
    vi.stubGlobal('SpeechRecognition', class {})
    try {
      for (const html of await fields()) expect(html).toContain('aria-label="Start voice input"')
    } finally {
      vi.stubGlobal('SpeechRecognition', undefined)
    }
  })

  it('shows no microphone control when the browser offers none', async () => {
    for (const html of await fields()) expect(html).not.toContain('voice input')
  })
})

describe('the New project block', () => {
  const render = (github: GithubStatus | undefined, error: { message: string; createdRepo: string | null } | null = null) =>
    renderToStaticMarkup(
      <NewProjectFields
        github={github}
        name="proj"
        repoUrl=""
        busy={false}
        error={error}
        onName={() => {}}
        onRepoUrl={() => {}}
      />,
    )
  const labels = (html: string) => (html.match(/<label[^>]*>.*?<\/label>/g) ?? []).map((l) => text(l).trim())

  it('offers to create the repository when this machine can', () => {
    const html = render({ can_create: true, reason: null })
    expect(labels(html)).toEqual(['Project name', 'Repo URL (optional)'])
    expect(text(html)).toContain('Leave the URL empty to create a private GitHub repository named proj')
    expect(html).not.toContain('aria-required')
  })

  it('requires the URL and says how to install gh when it is not installed', () => {
    const html = render({ can_create: false, reason: 'not_installed' })
    const shown = text(html)
    expect(labels(html)).toEqual(['Project name', 'Repo URL'])
    expect(shown).not.toMatch(/optional/i)
    expect(shown).not.toContain('Leave the URL empty')
    expect(shown).toContain('gh is not installed on the machine that runs AgentHub')
    expect(shown).toContain('Installing it and running gh auth login there lets this form create repositories')
    expect(html).toContain('aria-required="true"')
  })

  it('requires the URL and says how to log in when gh is not logged in', () => {
    const html = render({ can_create: false, reason: 'not_logged_in' })
    const shown = text(html)
    expect(labels(html)).toEqual(['Project name', 'Repo URL'])
    expect(shown).not.toContain('Leave the URL empty')
    expect(shown).toContain('gh is not logged in on the machine that runs AgentHub')
    expect(shown).toContain('Running gh auth login there lets this form create repositories')
  })

  it('requires the URL when gh did not answer or the server did not say', () => {
    for (const github of [{ can_create: false, reason: 'unknown' } as const, undefined]) {
      const html = render(github)
      expect(labels(html)).toEqual(['Project name', 'Repo URL'])
      expect(text(html)).toContain('gh did not answer on the machine that runs AgentHub')
    }
  })

  it('shows the error in the block', () => {
    const html = render({ can_create: false, reason: 'not_installed' }, { message: 'Enter the repo URL: this machine cannot create a GitHub repository.', createdRepo: null })
    expect(html).toContain('role="alert"')
    expect(text(html)).toContain('Enter the repo URL: this machine cannot create a GitHub repository.')
  })
})

describe('card description fields', () => {
  const textareas = (html: string) => html.match(/<textarea[^>]*>/g) ?? []
  const descriptionTag = (html: string) => html.match(/<textarea[^>]*aria-label="Description"[^>]*>/)?.[0] ?? ''

  it('opens "Add a card" as a 640px dialog naming the stage, with a 6-line description that follows its text', () => {
    const html = renderToStaticMarkup(<AddTicketForm stageId="backlog" onClose={() => {}} />)
    const tag = descriptionTag(html)
    for (const s of ['rows="6"', 'min-height:142px', 'field-sizing:content', 'max-height:60vh', 'placeholder="Description (optional)"']) {
      expect(tag).toContain(s)
    }
    expect(html).toMatch(/role="dialog"[^>]*max-width:640px/)
    expect(text(html)).toContain('Backlog')
  })

  it('gives the card dialog\'s editor settings 10 lines and the microphone', () => {
    const voice: Dictation = { supported: true, listening: false, error: null, toggle() {}, cancel() {} }
    const html = renderToStaticMarkup(
      <DescriptionField value="Retry failed deliveries." onChange={() => {}} minRows={10} voice={voice} />,
    )
    const tag = descriptionTag(html)
    expect(tag).toContain('rows="10"')
    expect(tag).toContain('min-height:222px')
    expect(html).toContain('Retry failed deliveries.')
    expect(html).toContain('aria-label="Start voice input"')
  })

  it('leaves the other text fields and the board as they were', async () => {
    openTicket(1)
    await loadTicketDetail()
    const newTask = renderToStaticMarkup(<NewTaskForm onClose={() => {}} />)
    const settings = renderToStaticMarkup(<SettingsPage />)
    const ticketDialog = renderToStaticMarkup(<TicketDialog />) // read mode: the comment box is its only field
    expect(textareas(newTask)).toEqual([expect.stringContaining('rows="5"')])
    expect(textareas(settings).length).toBeGreaterThan(0)
    for (const tag of textareas(settings)) expect(tag).toContain('rows="8"')
    expect(textareas(ticketDialog)).toEqual([expect.stringContaining('rows="3"')])
    for (const html of [newTask, settings, ticketDialog]) expect(html).not.toContain('field-sizing')
    expect(renderToStaticMarkup(<Board />)).not.toContain('role="dialog"')
  })
})

describe('the memory flush in Settings and its tokens', () => {
  const zeros = { sessions: 0, tokens: 0, facts_added: 0 }

  it('shows the switch, the flush model and the usage figures, whose sessions link to the page', () => {
    const html = renderToStaticMarkup(<SettingsPage />)
    const page = text(html)
    expect(page).toContain('Memory flush')
    expect(html).toMatch(/<input type="checkbox"[^>]*checked=""[^>]*\/>Save lasting facts when a task becomes done/)
    const flushModel = /<select[^>]*aria-label="Memory flush model"[^>]*>[\s\S]*?<\/select>/.exec(html)?.[0] ?? ''
    expect(flushModel).toContain('<option value="haiku" selected="">')
    const defaultModel = /<select[^>]*aria-label="Default model"[^>]*>[\s\S]*?<\/select>/.exec(html)?.[0] ?? ''
    expect(defaultModel).toContain('<option value="opus" selected="">')
    expect(page).toContain('Sessions Tokens Facts added Last 7 days 3 6.1k 2 All time 5 9.8k 4')
    expect(html).toMatch(/<a href="\/settings\/memory-flushes\?last_7_days=1"[^>]*>3<\/a>/)
    expect(html).toMatch(/<a href="\/settings\/memory-flushes"[^>]*>5<\/a>/)
  })

  it('shows 0 in every cell before the first flush, and both rows also with the switch off', async () => {
    try {
      await applyBoot({ memory_flush: false, memory_flush_usage: { last_7_days: zeros, all_time: zeros } })
      const html = renderToStaticMarkup(<SettingsPage />)
      expect(html).not.toMatch(/<input type="checkbox"[^>]*checked=""[^>]*\/>Save lasting facts/)
      expect(text(html)).toContain('Last 7 days 0 0 0 All time 0 0 0')
      expect(html).toMatch(/<a href="\/settings\/memory-flushes\?last_7_days=1"[^>]*>0<\/a>/)
      expect(html).toMatch(/<a href="\/settings\/memory-flushes"[^>]*>0<\/a>/)
    } finally {
      await applyBoot({})
    }
  })

  it('shows the memory tokens beside session and harness in the four places', async () => {
    openTask(3)
    await loadTaskDetail()
    expect(text(renderToStaticMarkup(<TaskDialog />))).toContain('12.3k session 3k harness 1.2k memory')
    expect(text(renderToStaticMarkup(<TasksPage />))).toContain('12.3k session 3k harness 1.2k memory')
    openTicket(1)
    await loadTicketDetail()
    const ticketPage = text(renderToStaticMarkup(<TicketDialog />))
    expect(ticketPage).toContain('Total 13.3k session 3k harness 3.6k memory') // the ticket's total
    expect(ticketPage).toContain('12.3k session 3k harness 1.2k memory') // a task of the ticket
  })
})

describe('knowledge base changes on the task, the ticket and in Activity', () => {
  it('highlights each kind of line in the task dialog, with links to the file and to the task', async () => {
    const lines = [
      'Saved to knowledge base: engineer/learned_reports.md: Reports are written in HTML.',
      'Removed from knowledge base: shared/learned_old.md: The old rule.',
      'Handed to DevOps (task 57): DevOps never restarts nginx without asking.',
      'Not saved, concerns DevOps, and no task was created for it: DevOps keeps the logs.',
      'Knowledge base updated by Engineer: engineer/notes.md (created)',
      'Knowledge base updated by Engineer: engineer/old notes.md (deleted)',
    ]
    const saved = answers['GET /api/tasks/3']
    try {
      answers['GET /api/tasks/3'] = { ...taskDetail, events: [...taskDetail.events, ...lines.map((l, i) => line(20 + i, 'knowledge', l))] }
      openTask(3)
      await loadTaskDetail()
      const html = renderToStaticMarkup(<TaskDialog />)
      const found = notes(html)
      expect(found).toHaveLength(lines.length) // no other chat kind carries the attribute
      expect(found.map((n) => shown(n).replace(/^ Knowledge base /, '').trim())).toEqual(lines)
      expect(found.map(buttons)).toEqual([
        ['engineer/learned_reports.md'],
        [],
        ['task 57'],
        [],
        ['engineer/notes.md'],
        [],
      ])
    } finally {
      answers['GET /api/tasks/3'] = saved
      await loadTaskDetail()
    }
  })

  const agentHubComment: Comment = {
    id: 14,
    ticket_id: 1,
    author_id: 'engineer',
    body:
      'Saved to knowledge base: engineer/learned_reports.md: Reports are written in HTML.\n' +
      'Removed from knowledge base: shared/learned_old.md: The old rule.',
    task_id: 3,
    reply_to_id: null,
    created_at: '2026-11-23T10:05:00Z',
    delivered_to: [],
    started: [],
    child_task: null,
    in_activity: 1,
    kind: 'knowledge',
  }

  it('shows AgentHub\'s comment in the ticket dialog under "AgentHub", highlighted, and other comments as before', async () => {
    const saved = answers['GET /api/tickets/1']
    try {
      answers['GET /api/tickets/1'] = { ...ticketDetail, comments: [...comments, agentHubComment] }
      openTicket(1)
      await loadTicketDetail()
      const html = renderToStaticMarkup(<TicketDialog />)
      const found = notes(html)
      expect(found).toHaveLength(1)
      const [note = ''] = found
      expect(shown(note)).toContain(
        'Knowledge base Saved to knowledge base: engineer/learned_reports.md: Reports are written in HTML. ' +
          'Removed from knowledge base: shared/learned_old.md: The old rule.',
      )
      expect(buttons(note)).toEqual(['engineer/learned_reports.md'])
      expect(html).toContain('aria-label="AgentHub"')
      expect(html).toContain('>AgentHub</span>')
      expect(text(html)).toContain('Done, see the report') // an AI user's comment, as markdown
    } finally {
      answers['GET /api/tickets/1'] = saved
      await loadTicketDetail()
    }
  })

  it('shows AgentHub\'s comment in Activity under "AgentHub", with a reply box for the AI user\'s task', async () => {
    const saved = answers['GET /api/activity'] as ActivityList
    try {
      answers['GET /api/activity'] = {
        items: [{ comment: agentHubComment, ticket: { id: 1, key: 'AH-1', title: 'Add retries' }, ai_user_id: 'engineer', task_id: 3 }, ...saved.items],
        unseen: 3,
      }
      await loadActivity()
      const html = renderToStaticMarkup(<ActivityPage />)
      expect(notes(html)).toHaveLength(1)
      expect(html).toContain('aria-label="AgentHub"')
      expect(text(html)).toContain('Done, see the report') // the Engineer's own entry
      expect(html.match(/Reply to Engineer/g)?.length).toBeGreaterThanOrEqual(2)
    } finally {
      answers['GET /api/activity'] = saved
      await loadActivity()
    }
  })
})

describe('the page "Memory flushes"', () => {
  const zeros = { sessions: 0, tokens: 0, facts_added: 0 }
  const session = (over: Partial<FlushSession>): FlushSession => ({
    id: 1,
    started_at: NOW - 60_000,
    duration_ms: 3000,
    outcome: 'completed',
    error: null,
    model: 'opus',
    tokens: 500,
    task: link(parentTask),
    ticket: { id: 1, key: 'AH-1', title: 'Add retries' },
    entries: [],
    ...over,
  })
  const list = (sessions: FlushSession[], summary = { sessions: sessions.length, tokens: 3000, facts_added: 2 }): FlushList => ({
    sessions,
    page: 1,
    page_size: 50,
    summary,
  })
  const four = [
    session({
      id: 4,
      tokens: 1500,
      entries: [
        { what: 'created', knowledge_base: 'engineer', file: 'learned_reports.md', ai_user_id: null, child_task_id: null, sentence: 'Reports are written in HTML.' },
        { what: 'changed', knowledge_base: 'shared', file: 'learned_language.md', ai_user_id: null, child_task_id: null, sentence: 'Answer in Spanish.' },
        { what: 'removed', knowledge_base: 'engineer', file: 'learned_old.md', ai_user_id: null, child_task_id: null, sentence: 'The old rule.' },
        { what: 'handed', knowledge_base: null, file: null, ai_user_id: 'devops', child_task_id: 6, sentence: 'DevOps asks before a restart.' },
        { what: 'not_saved', knowledge_base: null, file: null, ai_user_id: 'data_scientist', child_task_id: null, sentence: 'Plots use a log scale.' },
      ],
    }),
    session({ id: 3, task: link(tasks[2]), ticket: null, tokens: 400 }),
    session({ id: 2, outcome: 'failed', error: 'usage limit reached', tokens: 600 }),
    session({ id: 1, outcome: 'running', duration_ms: null, tokens: 0 }),
  ]

  const leave = () => setTab('board')

  it('opens from a figure of Settings with its filter, and asks the API for the same view', async () => {
    try {
      answers['GET /api/memory-flushes?last_7_days=1'] = list(four)
      openMemoryFlushes({ last7Days: true })
      await loadMemoryFlushes()
      expect(calls.some((c) => c.method === 'GET' && c.url === '/api/memory-flushes?last_7_days=1')).toBe(true)
      expect(getState().tab).toBe('settings')
      const html = renderToStaticMarkup(<App />)
      const page = text(html)
      expect(page).toContain('Memory flushes')
      for (const section of ['Default model', 'Role prompts', 'Knowledge bases', 'Claude login']) expect(page).not.toContain(section)
      expect(/<input[^>]*id="flushes-last-7-days"[^>]*>/.exec(html)?.[0]).toContain('checked=""')
      expect(/<input[^>]*id="flushes-changed-only"[^>]*>/.exec(html)?.[0]).not.toContain('checked')
    } finally {
      leave()
    }
  })

  it('shows each session with its task, ticket, AI user, model, tokens, result and changes', async () => {
    try {
      answers['GET /api/memory-flushes'] = list(four)
      openMemoryFlushes()
      await loadMemoryFlushes()
      const html = renderToStaticMarkup(<MemoryFlushesPage />)
      const rows = html.match(/<article data-flush-session="\d+"[\s\S]*?<\/article>/g) ?? []
      expect(rows).toHaveLength(4)
      const [saving, nothing, failed, running] = rows.map(text)
      expect(saving).toContain('Task 3 · Retry the webhook sender')
      expect(saving).toContain('AH-1 · Add retries')
      expect(saving).toContain('Engineer')
      expect(saving).toContain('opus') // the session's model; the bootstrap's flush model is haiku
      expect(saving).not.toContain('haiku')
      expect(saving).toContain('1.5k tokens')
      expect(saving).toContain('Saved 2, removed 1')
      expect(buttons(rows[0] ?? '')).toEqual([
        'Task 3 · Retry the webhook sender',
        'AH-1 · Add retries',
        'engineer/learned_reports.md',
        'shared/learned_language.md',
        'task 6',
      ])
      const savingShown = shown(rows[0] ?? '')
      expect(savingShown).toContain('created engineer/learned_reports.md: Reports are written in HTML.')
      expect(savingShown).toContain('changed shared/learned_language.md: Answer in Spanish.')
      expect(rows[0]).toContain('>engineer/learned_old.md</span>: The old rule.') // plain text, no link
      expect(savingShown).toContain('Handed to DevOps (task 6): DevOps asks before a restart.')
      expect(saving).toContain('Not saved, concerns Data Scientist, and no task was created for it: Plots use a log scale.')
      expect(nothing).toContain('Nothing to save')
      expect(nothing).not.toContain('AH-1')
      expect(nothing).toContain('Data Scientist')
      expect(failed).toContain('Failed: usage limit reached')
      expect(running).toContain('Running')
      expect(running).toContain('–') // no duration while it runs
      const page = text(html)
      expect(page).toContain('4 sessions · 3k tokens · 2 facts added')
      expect(page).not.toContain('Page 1 of')
    } finally {
      leave()
    }
  })

  it('pages 50 sessions at a time', async () => {
    try {
      answers['GET /api/memory-flushes'] = list(four, { sessions: 120, tokens: 60_000, facts_added: 30 })
      openMemoryFlushes()
      await loadMemoryFlushes()
      const page = text(renderToStaticMarkup(<MemoryFlushesPage />))
      expect(page).toContain('120 sessions · 60k tokens · 30 facts added')
      expect(page).toMatch(/Newer Page 1 of 3 Older/)
    } finally {
      leave()
    }
  })

  it('says when there is no session, and Settings shows again after a tab change', async () => {
    try {
      answers['GET /api/memory-flushes?changed=1'] = list([], zeros)
      openMemoryFlushes({ changedOnly: true })
      await loadMemoryFlushes()
      expect(text(renderToStaticMarkup(<MemoryFlushesPage />))).toContain('No session matches these filters.')
      answers['GET /api/memory-flushes'] = list([], zeros)
      openMemoryFlushes()
      await loadMemoryFlushes()
      expect(text(renderToStaticMarkup(<MemoryFlushesPage />))).toContain('No flush session yet.')
      setTab('settings')
      expect(getState().flushesView).toBeNull()
      const page = text(renderToStaticMarkup(<App />))
      expect(page).toContain('Role prompts')
      expect(page).not.toContain('Memory flushes')
    } finally {
      leave()
    }
  })
})

describe('phone layout', () => {
  // read from disk: vitest hands every .css import to the test as an empty string, ?raw included
  const phoneCss = readFileSync(new URL('./phone.css', import.meta.url), 'utf8')

  /** Each top-level block of a stylesheet (the text before its `{` and the text inside it), and whatever lies outside every block. */
  function topLevel(css: string): { blocks: { prelude: string; body: string }[]; outside: string } {
    const src = css.replace(/\/\*[\s\S]*?\*\//g, '')
    const blocks: { prelude: string; body: string }[] = []
    let outside = ''
    let depth = 0
    let start = 0
    let bodyStart = 0
    for (let i = 0; i < src.length; i++) {
      if (src[i] === '{') {
        if (depth === 0) {
          blocks.push({ prelude: src.slice(start, i).trim(), body: '' })
          bodyStart = i + 1
        }
        depth++
      } else if (src[i] === '}') {
        depth--
        if (depth === 0) {
          blocks[blocks.length - 1].body = src.slice(bodyStart, i)
          start = i + 1
        }
      } else if (depth === 0 && !/\s/.test(src[i])) {
        outside += src[i]
      }
    }
    // the preludes were counted as outside text too; drop them
    for (const { prelude } of blocks) outside = outside.replace(prelude.replace(/\s/g, ''), '')
    return { blocks, outside }
  }

  /** The declarations of the rule whose whole selector is `selector`, in the body of a block. */
  function declarations(body: string, selector: string): string {
    const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
    return new RegExp(`(?:^|\\})\\s*${escaped}\\s*\\{([^}]*)\\}`).exec(body)?.[1] ?? ''
  }

  const blockFor = (query: string) => topLevel(phoneCss).blocks.find((b) => b.prelude === `@media ${query}`)?.body ?? ''

  const classesIn = (html: string) => new Set([...html.matchAll(/class="([^"]*)"/g)].flatMap((m) => m[1].split(/\s+/)))

  it('keeps every rule inside a media query for phone widths or short screens', () => {
    const { blocks, outside } = topLevel(phoneCss)
    expect(outside).toBe('')
    expect(blocks.length).toBeGreaterThan(0)
    for (const { prelude } of blocks) {
      expect(prelude).toMatch(/^@media /)
      for (const query of prelude.slice('@media '.length).split(',')) {
        expect(query.trim()).toMatch(/^\((max-width: 640px|max-height: 500px)\)$/)
      }
    }
  })

  it('makes the task dialog exactly as tall as the screen, with a head that scrolls inside itself', () => {
    const shortScreen = blockFor('(max-width: 640px), (max-height: 500px)')
    const sheet = declarations(shortScreen, '.ah-sheet')
    expect(sheet).toMatch(/(^|;)\s*height: 100dvh/)
    expect(sheet).not.toMatch(/min-height/)
    expect(declarations(shortScreen, '.ah-task-head')).toMatch(/overflow-y: auto/)
    expect(declarations(shortScreen, '.ah-msg')).toMatch(/flex: 0 0 auto/)
  })

  it('puts the pencil of a task row at the end of the title line on a phone', () => {
    const phone = blockFor('(max-width: 640px)')
    expect(declarations(phone, '.ah-task-title .ah-editable')).toMatch(/display: flex !important/)
    expect(declarations(phone, '.ah-task-title .ah-pencil')).toMatch(/margin-left: auto/)
    const titles = renderToStaticMarkup(<TasksPage />).match(/<span class="ah-task-title"[\s\S]*?<\/button>/g) ?? []
    expect(titles.length).toBeGreaterThan(0)
    for (const title of titles) expect(title).toMatch(/<span class="ah-editable"[\s\S]*class="wb-ghost ah-pencil"/)
  })

  it('finds every class the stylesheet names on an element of some view', async () => {
    openTicket(1)
    openTask(3)
    await Promise.all([loadTicketDetail(), loadTaskDetail(), loadKnowledge()])
    const html = [
      renderToStaticMarkup(<App />),
      renderToStaticMarkup(<UsagePanel figures={boot.usage} users={boot.users} />),
      renderToStaticMarkup(<TasksPage />),
      renderToStaticMarkup(<SettingsPage />),
      renderToStaticMarkup(<TicketDialog />),
      renderToStaticMarkup(<TaskDialog />),
    ].join('')
    const shown = classesIn(html)
    const named = new Set([...phoneCss.matchAll(/\.(ah-[a-z-]+)/g)].map((m) => m[1]))
    expect(named.size).toBeGreaterThan(30)
    expect([...named].filter((c) => !shown.has(c))).toEqual([])
  })

  it('puts a Usage button in the header, and the figures and the users in its panel', () => {
    const header = /<header[\s\S]*?<\/header>/.exec(renderToStaticMarkup(<App />))?.[0] ?? ''
    expect(header).toMatch(/<button[^>]*class="wb-ghost ah-usage-toggle"[^>]*aria-expanded="false"[^>]*aria-controls="ah-usage-panel"[^>]*style="display:none/)
    expect(renderToStaticMarkup(<App />)).not.toContain('id="ah-usage-panel"')
    const panel = renderToStaticMarkup(<UsagePanel figures={boot.usage} users={boot.users} />)
    expect(panel).toMatch(/^<div id="ah-usage-panel" class="ah-usage-panel" style="display:none/)
    expect(text(panel)).toMatch(/Usage left Week\s+78%.*Fable week\s+63%/)
    for (const name of ['Pablo', 'Data Scientist', 'Engineer', 'DevOps']) expect(panel).toContain(`aria-label="${name}"`)
  })

  it('makes only the task dialog fill the screen', async () => {
    openTicket(1)
    openTask(3)
    await Promise.all([loadTicketDetail(), loadTaskDetail()])
    const task = renderToStaticMarkup(<TaskDialog />)
    expect(task).toMatch(/^<div class="ah-dialog-wrap ah-sheet-wrap"/)
    expect(task).toMatch(/role="dialog"[^>]*class="wb-dark ah-sheet"/)
    const others = [
      renderToStaticMarkup(<TicketDialog />),
      renderToStaticMarkup(<AddTicketForm stageId="backlog" onClose={() => {}} />),
      renderToStaticMarkup(<NewTaskForm onClose={() => {}} />),
    ]
    for (const html of others) {
      expect(html).toContain('class="ah-dialog-wrap"')
      expect(html).not.toContain('ah-sheet')
    }
  })

  it('gives the task row its cells and the card dialog its blocks the hooks of the phone layout', async () => {
    const rows = renderToStaticMarkup(<TasksPage />).match(/<div role="button"[\s\S]*?<\/svg><\/div>/g) ?? []
    expect(rows.length).toBeGreaterThan(0)
    for (const cls of ['ah-task-row', 'ah-task-status', 'ah-task-title', 'ah-task-model', 'ah-task-timer', 'ah-task-tokens', 'ah-task-stop']) {
      for (const row of rows) expect(row).toContain(cls)
    }
    for (const row of rows) expect(row).toMatch(/<svg class="ah-wide-only"[^>]*><path[^>]*><\/path><\/svg><\/div>$/) // the chevron
    openTicket(1)
    await loadTicketDetail()
    const card = renderToStaticMarkup(<TicketDialog />)
    expect(card).toMatch(/<div class="ah-ticket-body"[^>]*><div class="ah-ticket-main"/)
    expect(card).toContain('<aside class="ah-ticket-side"')
    expect(card).toContain('<section class="ah-ticket-comments"')
  })
})
