-- TASK-191: pinned chats. One row per (owner, room); `position` orders the pinned tiles (oldest pin first). A pinned chat is never
-- filed away by the auto-archive rule and never auto-deleted. Deleting a room removes its pins.
CREATE TABLE chat_pins (
  owner_id TEXT NOT NULL,
  room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
  position INTEGER NOT NULL,
  pinned_at TEXT NOT NULL,
  PRIMARY KEY (owner_id, room_id)
);
CREATE INDEX idx_chat_pins_owner ON chat_pins(owner_id, position);
