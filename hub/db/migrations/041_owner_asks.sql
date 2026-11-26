-- TASK-241: ask_owner. A question to Ayman with fixed options, the default the asker named, and when the default applies.
-- The text columns are never updated after insert: what he is shown is what an answer carries. `answered_by` 'ayman' is
-- written only by the console route behind his own session; `reply_message_id` stays NULL until the asker has been told.
CREATE TABLE owner_asks (
  id TEXT PRIMARY KEY,
  asker_id TEXT NOT NULL REFERENCES agents(id),
  question TEXT NOT NULL,
  options TEXT NOT NULL,           -- JSON list of 2-5 one-line strings
  default_option TEXT NOT NULL,
  deadline TEXT NOT NULL,
  created_at TEXT NOT NULL,
  answer TEXT,
  answered_by TEXT CHECK (answered_by IN ('ayman','default')),
  answered_at TEXT,
  reply_message_id TEXT,
  late_choice TEXT,                -- a tap that came after the default: kept so Ayman is told it was not sent
  late_at TEXT
);
CREATE INDEX owner_asks_open ON owner_asks(deadline) WHERE answered_at IS NULL;
CREATE INDEX owner_asks_asker ON owner_asks(asker_id, created_at);
