-- Version 4 → 5: a comment records that Pablo answered it; an answered comment is not listed in Activity.
-- The column has a default, so the version before this one can still insert comments into a version 5
-- file (a deploy that went back to the previous commit).
ALTER TABLE comments ADD COLUMN answered INTEGER NOT NULL DEFAULT 0;

-- Answered by a later comment of Pablo on the ticket. Comment ids grow in posting order.
UPDATE comments SET answered = 1
 WHERE author_id IN (SELECT id FROM users WHERE kind = 'ai')
   AND EXISTS (SELECT 1 FROM comments p JOIN users u ON u.id = p.author_id
                WHERE u.kind = 'human' AND p.ticket_id = comments.ticket_id AND p.id > comments.id);

-- Answered by a later chat message of Pablo in the posting task: a `user` line that delivers no comment.
-- Chat lines and comments share no counter, so the order is taken from created_at (whole seconds);
-- a message in the same second as the comment leaves the comment listed.
UPDATE comments SET answered = 1
 WHERE answered = 0 AND author_id IN (SELECT id FROM users WHERE kind = 'ai')
   AND EXISTS (SELECT 1 FROM task_events e
                WHERE e.task_id = comments.task_id AND e.kind = 'user' AND e.comment_id IS NULL
                  AND e.created_at > comments.created_at);
