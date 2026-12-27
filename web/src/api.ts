// Types and fetch helpers for the AgentHub HTTP API. URLs are relative, so the built UI works
// on whatever port the server listens on.

import { flushesQuery, type FlushesView } from './lib/memoryFlushes'

export type UserKind = 'human' | 'ai'

export interface User {
  id: string
  name: string
  kind: UserKind
  handle: string
  initials: string
  color: string
  prompt: string
}

export interface Stage {
  id: string
  name: string
}

export interface Project {
  name: string
  default_base: string
  repo: string
  ready: boolean
}

export interface Login {
  logged_in: boolean
  method: string | null
  subscription: string | null
  expires_at: string | null
  detail: string | null
}

/** Why this machine cannot create a GitHub repository. */
export type GithubBlock = 'not_installed' | 'not_logged_in' | 'unknown'

/** Whether `gh` on the machine that runs AgentHub can create a GitHub repository. */
export interface GithubStatus {
  can_create: boolean
  reason: GithubBlock | null
}

export type TaskStatus = 'running' | 'waiting_on_user' | 'done' | 'archived'
export type TaskOrigin = 'assignment' | 'mention' | 'manual' | 'ai_user'

export interface TaskRef {
  task_id: number
  ai_user_id: string
}

/** How a task is named where another task, a comment or a ticket points at it. */
export interface TaskLink {
  id: number
  ai_user_id: string
  title: string | null
  display_title: string
  status: TaskStatus
  /** The task it waits on (its parent, or the child it said it waits for); null: Pablo, or not waiting. */
  waiting_on: TaskRef | null
}

export interface HarnessRun {
  run_id: string
  status: string
  pending_kind: string | null
  tokens: number
}

export interface Task {
  id: number
  ticket_id: number | null
  ticket_key: string | null
  ticket_title: string | null
  ai_user_id: string
  origin: TaskOrigin
  title: string | null
  display_title: string
  title_source: 'ai' | 'human' | null
  model: string
  status: TaskStatus
  status_reason: string | null
  open: boolean
  running_ms: number
  running_since: number | null
  session_tokens: number
  harness_tokens: number
  /** Tokens of the memory flush sessions that ran after the task became done. */
  memory_flush_tokens: number
  harness_runs: HarnessRun[]
  /** The task that created this one; null when Pablo or AgentHub started it. */
  parent: TaskLink | null
  /** The tasks this one created, oldest first. */
  children: TaskLink[]
  waiting_on: TaskRef | null
  created_at: string
  updated_at: string
}

/** `ai_user`: a message from another AI user's task (`from_task`), never Pablo's.
 *  `knowledge`: AgentHub's line about a knowledge base change (the memory flush, or the AI user's own turn). */
export type ChatEventKind =
  | 'user'
  | 'notice'
  | 'ai_user'
  | 'assistant'
  | 'tool'
  | 'reply'
  | 'system'
  | 'error'
  | 'knowledge'

export interface ChatEvent {
  id: number
  kind: ChatEventKind
  text: string
  created_at: string
  comment_id: number | null
  queued: boolean
  from_task: TaskRef | null
}

export interface TaskDetail extends Task {
  events: ChatEvent[]
}

export interface Comment {
  id: number
  ticket_id: number
  author_id: string
  body: string
  task_id: number | null
  reply_to_id: number | null
  created_at: string
  delivered_to: TaskRef[]
  started: TaskRef[]
  /** The child task this comment announces. */
  child_task: TaskLink | null
  /** 0 for a comment of a task that answered to another task when it was posted. */
  in_activity: number
  /** `knowledge`: written by AgentHub about a knowledge base change of the task in `task_id`; `author_id`
   *  then holds that task's AI user. */
  kind: 'comment' | 'knowledge'
}

export interface Ticket {
  id: number
  key: string
  title: string
  description: string
  stage: string
  position: number
  assignee_id: string
  model: string
  project: string | null
  labels: string[]
  comment_count: number
  task_status: TaskStatus | null
  /** The AI user the newest task waits on; null: Pablo, or not waiting. */
  task_waiting_on: string | null
  /** The user who created the ticket: `pablo`, or the AI user whose task filed it. */
  created_by_id: string
  /** The task whose session created the ticket; null for Pablo's. */
  created_by_task_id: number | null
  created_at: string
  updated_at: string
  /** When the ticket last entered Done; null in any other stage. */
  done_at: string | null
  /** When the ticket was archived; null unless `stage` is `archived`. */
  archived_at: string | null
}

export interface TicketDetail extends Ticket {
  comments: Comment[]
  tasks: Task[]
  session_tokens: number
  harness_tokens: number
  memory_flush_tokens: number
  project_info: Project | null
  warning?: string
}

/** The last figure one limit of the Claude account reported in a turn or a harness step. */
export interface UsageFigure {
  /** The limit's window as Claude names it: `seven_day`, `five_hour`, `seven_day_overage_included`, … */
  limit: string
  /** Share used, 0 to 1; null only for a reached limit that reported no share. */
  used: number | null
  /** Epoch seconds. */
  resets_at: number
  reached: boolean
  read_at: string
}

/** What the memory flush used in one period: sessions run, their tokens, files they created or changed. */
export interface FlushUsageRow {
  sessions: number
  tokens: number
  facts_added: number
}

export interface FlushUsage {
  last_7_days: FlushUsageRow
  all_time: FlushUsageRow
}

/** The settings `GET /api/settings` answers; the bootstrap carries the same fields. */
export interface Settings {
  default_model: string
  /** The switch: a task that becomes done runs a memory flush session. */
  memory_flush: boolean
  memory_flush_model: string
  memory_flush_usage: FlushUsage
}

export type SettingsPatch = Partial<Pick<Settings, 'default_model' | 'memory_flush' | 'memory_flush_model'>>

export interface Bootstrap {
  users: User[]
  stages: Stage[]
  models: string[]
  default_model: string
  memory_flush: boolean
  memory_flush_model: string
  memory_flush_usage: FlushUsage
  projects: Project[]
  login: Login
  github: GithubStatus
  /** One entry per known limit; empty when none is known. */
  usage: UsageFigure[]
  server_time: string | number
}

export interface ActivityItem {
  comment: Comment
  ticket: { id: number; key: string; title: string }
  ai_user_id: string
  task_id: number | null
}

export interface ActivityList {
  items: ActivityItem[]
  unseen: number
}

export interface CommentResult {
  comment: Comment
  delivered_to: number[]
  started: number[]
}

export type TicketPatch = Partial<
  Pick<Ticket, 'title' | 'description' | 'stage' | 'position' | 'assignee_id' | 'model'>
>

interface NewTicketBase {
  title: string
  description: string
  stage: string
  assignee_id: string
  model: string
}

// Exactly one of `project` (a registered name, or null for "No project") and `new_project`.
export type NewTicket =
  | (NewTicketBase & { project: string | null })
  | (NewTicketBase & { new_project: { name: string; repo_url?: string } })

export type TaskFilter = TaskStatus | 'all'

/** One thing a memory flush session did: a file it created, changed or removed, or a fact about another role. */
export interface FlushEntry {
  what: 'created' | 'changed' | 'removed' | 'handed' | 'not_saved'
  /** The knowledge base and the file of a `created`, `changed` or `removed` entry. */
  knowledge_base: string | null
  file: string | null
  /** The AI user a `handed` or `not_saved` fact concerns. */
  ai_user_id: string | null
  /** The task that took a `handed` fact. */
  child_task_id: number | null
  sentence: string
}

/** One memory flush session, as the page "Memory flushes" lists it. */
export interface FlushSession {
  id: number
  /** Epoch milliseconds. */
  started_at: number
  /** Null while it runs, and for a session a restart cut. */
  duration_ms: number | null
  outcome: 'completed' | 'failed' | 'running'
  /** Why it failed. */
  error: string | null
  /** The model the session ran on. */
  model: string
  tokens: number
  task: TaskLink
  ticket: { id: number; key: string; title: string } | null
  entries: FlushEntry[]
}

/** One page of flush sessions under the filters, and the sums over every session under them. */
export interface FlushList {
  sessions: FlushSession[]
  page: number
  page_size: number
  summary: FlushUsageRow
}

/** One file of a knowledge base (an AI user's or `shared`), as read from the private folder or as just written to it. */
export interface KnowledgeFile {
  /** The knowledge base: an AI user's id, or `shared`. */
  user_id: string
  name: string
  content: string
  /** Set when the change is saved in the private folder but was not pushed: the reason. */
  warning?: string
}

export interface KnowledgeDeletion {
  user_id: string
  name: string
  deleted: true
  warning?: string
}

/** A refused request: `message` is the server's text, `body` the parsed answer. */
export class ApiError extends Error {
  readonly status: number
  readonly body: unknown

  constructor(message: string, status: number, body: unknown) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.body = body
  }
}

/** The body of a refusal as an object, so callers can read extra fields such as `created_repo`. */
export function errorBody(err: unknown): Record<string, unknown> {
  if (err instanceof ApiError && err.body && typeof err.body === 'object') {
    return err.body as Record<string, unknown>
  }
  return {}
}

export function errorMessage(err: unknown): string {
  if (err instanceof Error) return err.message
  return String(err)
}

function messageOf(status: number, statusText: string, body: unknown): string {
  if (body && typeof body === 'object') {
    const b = body as Record<string, unknown>
    if (typeof b.message === 'string' && b.message) return b.message
    if (typeof b.detail === 'string' && b.detail) return b.detail
    if (Array.isArray(b.detail)) {
      const parts = b.detail
        .map((d) => (d && typeof d === 'object' ? (d as Record<string, unknown>).msg : null))
        .filter((m): m is string => typeof m === 'string')
      if (parts.length) return parts.join('; ')
    }
  }
  if (typeof body === 'string' && body.trim()) return body.trim().slice(0, 300)
  return `Request failed: ${status} ${statusText}`.trim()
}

async function request<T>(method: 'GET' | 'POST' | 'PATCH' | 'DELETE', path: string, body?: unknown): Promise<T> {
  const init: RequestInit = { method, headers: { Accept: 'application/json' } }
  if (method !== 'GET') {
    // The server refuses a mutation without a JSON body, so even an empty one is sent as {}.
    init.headers = { ...init.headers, 'Content-Type': 'application/json' }
    init.body = JSON.stringify(body ?? {})
  }
  let res: Response
  try {
    res = await fetch(path, init)
  } catch (err) {
    throw new ApiError(`Cannot reach the AgentHub server (${errorMessage(err)})`, 0, null)
  }
  const text = await res.text()
  let data: unknown = null
  if (text) {
    try {
      data = JSON.parse(text)
    } catch {
      data = text
    }
  }
  if (!res.ok) throw new ApiError(messageOf(res.status, res.statusText, data), res.status, data)
  return data as T
}

const get = <T>(path: string) => request<T>('GET', path)
const post = <T>(path: string, body?: unknown) => request<T>('POST', path, body)
const patch = <T>(path: string, body: unknown) => request<T>('PATCH', path, body)
const del = <T>(path: string) => request<T>('DELETE', path)

const knowledgeUrl = (userId: string, name: string) =>
  `/api/knowledge/${encodeURIComponent(userId)}/${encodeURIComponent(name)}`

export const api = {
  bootstrap: () => get<Bootstrap>('/api/bootstrap'),

  tickets: () => get<{ tickets: Ticket[] }>('/api/tickets'),
  ticket: (id: number) => get<TicketDetail>(`/api/tickets/${id}`),
  createTicket: (body: NewTicket) => post<TicketDetail>('/api/tickets', body),
  updateTicket: (id: number, body: TicketPatch) => patch<TicketDetail>(`/api/tickets/${id}`, body),
  comment: (ticketId: number, body: string, replyTo?: number) =>
    post<CommentResult>(
      `/api/tickets/${ticketId}/comments`,
      replyTo === undefined ? { body } : { body, reply_to: replyTo },
    ),

  tasks: (status?: TaskFilter) =>
    get<{ tasks: Task[] }>(status ? `/api/tasks?status=${encodeURIComponent(status)}` : '/api/tasks'),
  task: (id: number) => get<TaskDetail>(`/api/tasks/${id}`),
  createTask: (body: { ai_user_id: string; message: string; model: string }) =>
    post<TaskDetail>('/api/tasks', body),
  updateTask: (id: number, body: { title?: string; model?: string }) =>
    patch<TaskDetail>(`/api/tasks/${id}`, body),
  sendMessage: (id: number, text: string) => post<TaskDetail>(`/api/tasks/${id}/messages`, { text }),
  stopTask: (id: number) => post<TaskDetail>(`/api/tasks/${id}/stop`, {}),
  archiveTask: (id: number) => post<TaskDetail>(`/api/tasks/${id}/archive`, {}),

  activity: () => get<ActivityList>('/api/activity'),
  activitySeen: () => post<{ unseen: number }>('/api/activity/seen', {}),

  updateUser: (id: string, prompt: string) => patch<User>(`/api/users/${encodeURIComponent(id)}`, { prompt }),
  settings: () => get<Settings>('/api/settings'),
  /** Any of the three settings; answers every setting as stored. */
  updateSettings: (body: SettingsPatch) => patch<Settings>('/api/settings', body),
  memoryFlushes: (view: FlushesView) => get<FlushList>(`/api/memory-flushes${flushesQuery(view)}`),
  login: () => get<Login>('/api/login'),

  /** The file names of every knowledge base, by AI user id, and `shared` last. */
  knowledge: () => get<{ knowledge: Record<string, string[]> }>('/api/knowledge'),
  knowledgeFile: (userId: string, name: string) => get<KnowledgeFile>(knowledgeUrl(userId, name)),
  createKnowledgeFile: (userId: string, name: string, content: string) =>
    post<KnowledgeFile>(`/api/knowledge/${encodeURIComponent(userId)}`, { name, content }),
  saveKnowledgeFile: (userId: string, name: string, content: string) =>
    patch<KnowledgeFile>(knowledgeUrl(userId, name), { content }),
  deleteKnowledgeFile: (userId: string, name: string) => del<KnowledgeDeletion>(knowledgeUrl(userId, name)),
}

export interface ServerEvent {
  topic: 'tickets' | 'tasks' | 'activity' | 'settings' | 'users' | 'projects' | 'usage' | 'knowledge' | 'memory_flushes'
  id?: number
}

export const EVENTS_URL = '/api/events'
