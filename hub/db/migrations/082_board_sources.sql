-- BOARD C: what the hub reads for Ayman, and what waits to be sorted. Only adds tables. No words of a message are in any of them.
CREATE TABLE sources (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN ('gmail','calendar','drive','imessage')),
  label TEXT NOT NULL,                 -- 'Personal Gmail': his own word for it
  account TEXT NOT NULL DEFAULT '',    -- which stored sign-in (a name, never a token)
  state TEXT NOT NULL DEFAULT 'off' CHECK (state IN ('off','on')),
  collector TEXT NOT NULL UNIQUE,      -- its row in collectors: cursor, last success, alarm
  options TEXT NOT NULL DEFAULT '{}',  -- JSON
  connected_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE (kind, account)
);

-- the chats he ticked. One that is not here is never read
CREATE TABLE source_chats (
  source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
  chat_id TEXT NOT NULL,
  name TEXT NOT NULL DEFAULT '',
  since TEXT NOT NULL,                 -- ticked at: older messages are not read
  PRIMARY KEY (source_id, chat_id)
);

-- mails that are never handed to the sorter (sign-in codes, passwords, security, the hub's own): only how many, by his day
CREATE TABLE source_private (
  source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
  day TEXT NOT NULL,                   -- 2026-12-29, America/Chicago
  n INTEGER NOT NULL,
  PRIMARY KEY (source_id, day)
);

CREATE TABLE sort_queue (
  source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
  outside_id TEXT NOT NULL,
  thread_id TEXT NOT NULL,             -- a conversation is sorted in one go
  arrived_at TEXT NOT NULL,
  queued_at TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'waiting' CHECK (state IN ('waiting','taken','done','dropped')),
  batch_id TEXT,                       -- the batch that took it (part D)
  attempts INTEGER NOT NULL DEFAULT 0,
  not_before TEXT,
  last_error TEXT,                     -- a short code
  PRIMARY KEY (source_id, outside_id)
);
CREATE INDEX sort_queue_waiting ON sort_queue(state, source_id, thread_id, arrived_at);
