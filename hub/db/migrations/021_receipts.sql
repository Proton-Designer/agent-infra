-- TASK-183: read receipts for Ayman's own messages. One row per delivery/read/working signal; no message content.
-- 'read' rows come from a trigger on every cursor advance (read_inbox, POST /v1/inbox/read, console reads), so every path counts.
-- 'delivered' rows are written when a push stream yields Ayman's message to the agent; 'working' rows by the explicit "I'm on it" call.
CREATE TABLE receipt_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  room_id TEXT NOT NULL,
  agent_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('delivered','read','working')),
  seq INTEGER NOT NULL,
  at TEXT NOT NULL
);
CREATE INDEX idx_receipt_room_agent ON receipt_events(room_id, agent_id, kind, seq);
CREATE INDEX idx_receipt_at ON receipt_events(at);
CREATE TRIGGER members_read_receipt AFTER UPDATE OF last_read_seq ON members
WHEN NEW.last_read_seq > OLD.last_read_seq
BEGIN
  INSERT INTO receipt_events(room_id, agent_id, kind, seq, at)
  VALUES (NEW.room_id, NEW.agent_id, 'read', NEW.last_read_seq, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'));
END;
