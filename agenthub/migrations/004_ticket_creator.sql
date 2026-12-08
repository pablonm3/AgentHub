-- Version 3 → 4: a ticket names who created it and, for an AI user, the task whose session created it.
-- Every existing ticket was created by Pablo. Both columns have a default, so the version before this
-- one can still insert tickets into a version 4 file (a deploy that went back to the previous commit).
ALTER TABLE tickets ADD COLUMN created_by_id TEXT NOT NULL DEFAULT 'pablo' REFERENCES users(id);
ALTER TABLE tickets ADD COLUMN created_by_task_id INTEGER REFERENCES tasks(id);
