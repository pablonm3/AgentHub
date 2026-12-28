-- AgentHub database at version 5, applied by db.Database to an empty file (PRAGMA user_version 0).
-- An older file is brought here by migrations/; a migrated file and a fresh one have the same tables.

CREATE TABLE users (
    id       TEXT PRIMARY KEY,
    name     TEXT NOT NULL,
    kind     TEXT NOT NULL CHECK (kind IN ('human', 'ai')),
    handle   TEXT NOT NULL UNIQUE,
    initials TEXT NOT NULL,
    color    TEXT NOT NULL,
    prompt   TEXT
);

CREATE TABLE settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- project: a name registered in private/harness.yaml; NULL is "No project". Shown as AH-<id>.
-- stage: one of the five board stages (tickets.STAGE_IDS), or 'archived': in the archive, on no board column
-- created_by_id: the user who created the ticket; set once by the server, never changed
-- created_by_task_id: the task whose session created it (an AI user's ticket); NULL for Pablo's
-- done_at: when the ticket last entered Done; NULL in every other stage
-- archived_at: when the ticket was archived; NULL unless stage is 'archived'
CREATE TABLE tickets (
    id                 INTEGER PRIMARY KEY,
    title              TEXT NOT NULL,
    description        TEXT NOT NULL DEFAULT '',
    stage              TEXT NOT NULL,
    position           REAL NOT NULL,
    assignee_id        TEXT NOT NULL REFERENCES users(id),
    model              TEXT NOT NULL,
    project            TEXT,
    labels             TEXT NOT NULL DEFAULT '[]',
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    created_by_id      TEXT NOT NULL DEFAULT 'pablo' REFERENCES users(id),
    created_by_task_id INTEGER REFERENCES tasks(id),
    done_at            TEXT,
    archived_at        TEXT
);

-- task_id: the task that posted the comment (AI comments only).
-- in_activity: 0 for a comment posted by a child task while it answered to its parent task
-- kind: comment | knowledge (written by AgentHub about a knowledge base change of the task in task_id;
-- author_id then holds that task's AI user, because the column must name a user)
CREATE TABLE comments (
    id          INTEGER PRIMARY KEY,
    ticket_id   INTEGER NOT NULL REFERENCES tickets(id),
    author_id   TEXT NOT NULL REFERENCES users(id),
    body        TEXT NOT NULL,
    task_id     INTEGER,
    reply_to_id INTEGER,
    created_at  TEXT NOT NULL,
    in_activity INTEGER NOT NULL DEFAULT 1,
    kind        TEXT NOT NULL DEFAULT 'comment' CHECK (kind IN ('comment', 'knowledge'))
);

-- origin_comment_id: the comment that started a mention task, or that announces a child task (origin ai_user)
-- parent_task_id: the task whose session created this one (origin ai_user)
-- waiting_on_task_id: the child task a waiting parent said it waits for; NULL unless status is waiting_on_user
CREATE TABLE tasks (
    id                 INTEGER PRIMARY KEY,
    ticket_id          INTEGER REFERENCES tickets(id),
    ai_user_id         TEXT NOT NULL REFERENCES users(id),
    origin             TEXT NOT NULL CHECK (origin IN ('assignment', 'mention', 'manual', 'ai_user')),
    origin_comment_id  INTEGER,
    parent_task_id     INTEGER REFERENCES tasks(id),
    title              TEXT,
    title_source       TEXT CHECK (title_source IN ('ai', 'human')),
    model              TEXT NOT NULL,
    status             TEXT NOT NULL CHECK (status IN ('running', 'waiting_on_user', 'done', 'archived')),
    status_reason      TEXT,
    waiting_on_task_id INTEGER REFERENCES tasks(id),
    session_id         TEXT,
    system_prompt      TEXT NOT NULL,
    token              TEXT NOT NULL UNIQUE,
    running_ms         INTEGER NOT NULL DEFAULT 0,
    running_since      INTEGER,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);

-- at most one open task of one AI user on one ticket (AC4, AC45)
CREATE UNIQUE INDEX one_open_task_per_ai_user_and_ticket ON tasks(ticket_id, ai_user_id)
    WHERE ticket_id IS NOT NULL AND status <> 'archived';

-- one row per AI turn; the token columns hold this turn's own use
CREATE TABLE turns (
    id                    INTEGER PRIMARY KEY,
    task_id               INTEGER NOT NULL REFERENCES tasks(id),
    started_at            INTEGER NOT NULL,
    ended_at              INTEGER,
    last_event_at         INTEGER,
    model                 TEXT,
    session_id            TEXT,
    outcome               TEXT CHECK (outcome IN ('completed', 'stopped', 'failed', 'interrupted')),
    input_tokens          INTEGER NOT NULL DEFAULT 0,
    output_tokens         INTEGER NOT NULL DEFAULT 0,
    cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens     INTEGER NOT NULL DEFAULT 0
);

-- kind: user (Pablo) | ai_user (another task's AI user) | notice | assistant | tool | reply | system | error
--       | knowledge (AgentHub's line about a knowledge base change: the memory flush's, or a turn's)
-- a user, ai_user or notice row with turn_id NULL is queued, not yet delivered
-- turn_id -1 (NO_TURN in tasks.py): delivered, but not part of a model turn (system, error, gate events)
-- comment_id: the ticket comment this user event delivers (one comment can reach several tasks)
-- from_task_id: the task that sent an ai_user row
CREATE TABLE task_events (
    id           INTEGER PRIMARY KEY,
    task_id      INTEGER NOT NULL REFERENCES tasks(id),
    turn_id      INTEGER,
    comment_id   INTEGER,
    kind         TEXT NOT NULL,
    text         TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    from_task_id INTEGER
);
CREATE INDEX task_events_by_task ON task_events(task_id, id);

-- the token columns hold the sum over the run's step executions
-- status: running | paused | done | failed | blocked (from state.json) | stopped (by Pablo) | interrupted (by a restart)
-- pending_kind: gate | question, while the paused run waits on an answer (NULL otherwise)
CREATE TABLE harness_runs (
    run_id                TEXT PRIMARY KEY,
    task_id               INTEGER NOT NULL REFERENCES tasks(id),
    workflow              TEXT NOT NULL,
    feature               TEXT NOT NULL,
    project               TEXT NOT NULL,
    status                TEXT NOT NULL,
    pid                   INTEGER,
    pending_kind          TEXT,
    pending_decision_file TEXT,
    pending_posted_at     TEXT,
    input_tokens          INTEGER NOT NULL DEFAULT 0,
    output_tokens         INTEGER NOT NULL DEFAULT 0,
    cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens     INTEGER NOT NULL DEFAULT 0,
    started_at            TEXT NOT NULL,
    ended_at              TEXT
);

-- one row per memory flush session of a task; the token columns hold that session's use
-- upto_event_id: the last chat line the flush read; the newest completed row is the task's last flush
-- model: the model this session ran on (the setting as it was when the session started)
-- outcome: completed | failed; NULL while it runs. error: why it failed
CREATE TABLE memory_flushes (
    id                    INTEGER PRIMARY KEY,
    task_id               INTEGER NOT NULL REFERENCES tasks(id),
    upto_event_id         INTEGER NOT NULL,
    model                 TEXT NOT NULL,
    started_at            INTEGER NOT NULL,
    ended_at              INTEGER,
    outcome               TEXT CHECK (outcome IN ('completed', 'failed')),
    error                 TEXT,
    input_tokens          INTEGER NOT NULL DEFAULT 0,
    output_tokens         INTEGER NOT NULL DEFAULT 0,
    cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens     INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX memory_flushes_by_task ON memory_flushes(task_id);

-- what a memory flush session did, in the order of its lines on the task; written once, never changed
-- what: created | changed | removed: a file (knowledge_base, file)
--       handed | not_saved: a fact about another role (ai_user_id; child_task_id: the task that took it, handed only)
CREATE TABLE memory_flush_entries (
    id             INTEGER PRIMARY KEY,
    flush_id       INTEGER NOT NULL REFERENCES memory_flushes(id),
    what           TEXT NOT NULL CHECK (what IN ('created', 'changed', 'removed', 'handed', 'not_saved')),
    knowledge_base TEXT,
    file           TEXT,
    ai_user_id     TEXT REFERENCES users(id),
    child_task_id  INTEGER REFERENCES tasks(id),
    sentence       TEXT NOT NULL
);
CREATE INDEX memory_flush_entries_by_flush ON memory_flush_entries(flush_id);
