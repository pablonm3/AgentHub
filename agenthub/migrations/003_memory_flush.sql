-- Version 2 → 3: the memory flush. One row per flush session of a task and one row per thing a
-- session did; a comment can be AgentHub's note about a knowledge base change; the flush's two settings.
-- Run by db.Database in one transaction with foreign keys off.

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

-- kind: comment | knowledge (written by AgentHub about a knowledge base change of the task in task_id;
-- author_id then holds that task's AI user, because the column must name a user)
ALTER TABLE comments ADD COLUMN kind TEXT NOT NULL DEFAULT 'comment' CHECK (kind IN ('comment', 'knowledge'));

INSERT OR IGNORE INTO settings (key, value) VALUES ('memory_flush', 'on');
INSERT OR IGNORE INTO settings (key, value) VALUES ('memory_flush_model', 'opus');
