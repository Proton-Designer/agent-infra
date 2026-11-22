-- Email bridge (TASK-024): what we emailed (so a reply can only map to a doorbell we sent, once, in a
-- window, a few times) and what we have already looked at (the bridge has gmail.readonly +
-- gmail.send only: it cannot mark mail read, so it dedupes on Gmail id AND on the Message-ID header).
CREATE TABLE email_out (
  message_id TEXT PRIMARY KEY,      -- the hub message the doorbell was about (the id: in the subject)
  room_id TEXT NOT NULL,
  agent_id TEXT NOT NULL,           -- the bridged identity (e.g. spectre)
  gmail_id TEXT,
  gmail_thread_id TEXT,
  sent_at TEXT NOT NULL,
  replies INTEGER NOT NULL DEFAULT 0  -- replies accepted for this doorbell (capped)
);
CREATE TABLE email_seen (
  gmail_id TEXT PRIMARY KEY,
  at TEXT NOT NULL,
  outcome TEXT NOT NULL,            -- posted | dropped:<reason>
  rfc_message_id TEXT               -- the Message-ID header: a replayed mail has a new Gmail id but the same one
);
CREATE UNIQUE INDEX idx_email_seen_rfc ON email_seen(rfc_message_id) WHERE rfc_message_id IS NOT NULL;
