-- Email bridge (TASK-024): what we emailed (so a reply can only map to a doorbell we sent) and what
-- we have already looked at (the bridge has gmail.readonly + gmail.send only: it cannot mark mail read).
CREATE TABLE email_out (
  message_id TEXT PRIMARY KEY,      -- the hub message the doorbell was about (the id: in the subject)
  room_id TEXT NOT NULL,
  agent_id TEXT NOT NULL,           -- the bridged identity (e.g. spectre)
  gmail_id TEXT,
  gmail_thread_id TEXT,
  sent_at TEXT NOT NULL
);
CREATE TABLE email_seen (
  gmail_id TEXT PRIMARY KEY,
  at TEXT NOT NULL,
  outcome TEXT NOT NULL             -- posted | dropped:<reason>
);
