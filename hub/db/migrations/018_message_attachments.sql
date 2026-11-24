-- TASK-165: files and images attached to messages. Bytes live on disk under <hub data dir>/attachments/<room>/<id> (never in the DB).
-- message_id NULL = uploaded but not yet sent (pending; swept after an hour).
CREATE TABLE attachments (
  id TEXT PRIMARY KEY,
  room_id TEXT NOT NULL REFERENCES rooms(id),
  uploader_id TEXT NOT NULL REFERENCES agents(id),
  message_id TEXT REFERENCES messages(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  mime TEXT NOT NULL,
  size INTEGER NOT NULL,
  sha256 TEXT NOT NULL,
  is_image INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
CREATE INDEX idx_attachments_message ON attachments(message_id);
CREATE INDEX idx_attachments_pending ON attachments(uploader_id) WHERE message_id IS NULL;
