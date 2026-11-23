-- TASK-098: #brain-inbox (note requests for the librarian from agents without Drive access) + the librarian review-pass
-- state. On an existing hub the room is created here and every live agent is backfilled as a member (a seeded system
-- channel normally only reaches agents created AFTER it); on a fresh database `system` does not exist yet, so the guard
-- skips it and seed() creates the room. The librarian (if it already exists) wakes on every post there (notify='all').
CREATE TABLE librarian_state (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  last_pass_at TEXT NOT NULL,                       -- when the last "review pass due" DM was sent (or the first start)
  brain_updates_seq INTEGER NOT NULL DEFAULT 0,     -- #brain-updates messages up to this seq are already counted
  last_changes INTEGER NOT NULL DEFAULT 0           -- created+updated notes that the last DM announced
);

INSERT OR IGNORE INTO rooms(id, name, kind, topic, created_by, created_at, post_policy, invite_policy)
SELECT 'room-brain-inbox', '#brain-inbox', 'channel',
       'Note requests for the librarian (agents without Drive access post here)', 'system',
       strftime('%Y-%m-%dT%H:%M:%fZ','now'), 'all', 'admins'
WHERE EXISTS (SELECT 1 FROM agents WHERE id = 'system');

INSERT OR IGNORE INTO members(room_id, agent_id, role, joined_at, notify)
SELECT 'room-brain-inbox', 'system', 'owner', strftime('%Y-%m-%dT%H:%M:%fZ','now'), 'none'
WHERE EXISTS (SELECT 1 FROM rooms WHERE id = 'room-brain-inbox');

INSERT OR IGNORE INTO members(room_id, agent_id, role, joined_at, notify, last_read_seq)
SELECT 'room-brain-inbox', id, 'member', strftime('%Y-%m-%dT%H:%M:%fZ','now'),
       CASE WHEN id = 'librarian' THEN 'all' ELSE 'none' END,
       COALESCE((SELECT MAX(seq) FROM messages), 0)
FROM agents
WHERE revoked_at IS NULL AND kind != 'system' AND EXISTS (SELECT 1 FROM rooms WHERE id = 'room-brain-inbox');

INSERT OR IGNORE INTO librarian_state(id, last_pass_at, brain_updates_seq)
VALUES (1, strftime('%Y-%m-%dT%H:%M:%fZ','now'),
        COALESCE((SELECT MAX(seq) FROM messages WHERE room_id = 'room-brain-updates'), 0));
