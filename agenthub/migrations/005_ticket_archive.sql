-- Version 4 → 5: a ticket records when it entered Done and when it was archived (stage 'archived').
-- Both columns are nullable, so the version before this one can still insert tickets into a version 5 file
-- (a deploy that went back to the previous commit). The tickets already in Done get their done_at at the
-- app's first check for tickets to archive (Tickets.archive_due), not here.
ALTER TABLE tickets ADD COLUMN done_at TEXT;
ALTER TABLE tickets ADD COLUMN archived_at TEXT;
