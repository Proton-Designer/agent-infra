-- SAGE-ITEMS: the board. One row per real thing (a call, a flight, a mail that matters), the ids it is known by, and the one queue
-- every notice to Ayman about shared sources goes through. Only adds tables; nothing reads them until items_sender_mode is set.
CREATE TABLE items (
  id TEXT PRIMARY KEY,                 -- never changes; the ids of the outside world are in item_aliases
  kind TEXT NOT NULL CHECK (kind IN ('calendar','flight','mail','recording','forwarded','report','system')),
  area TEXT,
  severity TEXT NOT NULL DEFAULT 'ordinary' CHECK (severity IN ('critical','ordinary')),  -- set by hub rules only
  state TEXT NOT NULL CHECK (state IN ('candidate','open','assigned','owned','closed','cancelled')),
  title TEXT,                          -- outside text: shown to Ayman only
  start_at TEXT,
  end_at TEXT,
  all_day INTEGER NOT NULL DEFAULT 0,
  place TEXT,
  detail TEXT NOT NULL DEFAULT '{}',   -- JSON: gate, status, flight, ...
  revision INTEGER NOT NULL DEFAULT 1, -- +1 per change of time, place, gate or status
  told_revision INTEGER NOT NULL DEFAULT 0,  -- the newest revision a push went out for
  owner_id TEXT,
  turn INTEGER NOT NULL DEFAULT 0,
  accept_by TEXT,
  finish_by TEXT,
  outcome TEXT,
  outside INTEGER NOT NULL DEFAULT 0,  -- 1 = came from someone outside
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  closed_at TEXT
);
CREATE INDEX items_state_start ON items(state, start_at);

CREATE TABLE item_aliases (
  source TEXT NOT NULL,
  outside_id TEXT NOT NULL,
  item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  PRIMARY KEY (source, outside_id)
);
CREATE INDEX item_aliases_item ON item_aliases(item_id);

CREATE TABLE item_outbox (
  id TEXT PRIMARY KEY,
  item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  purpose TEXT NOT NULL,
  revision INTEGER NOT NULL,
  slot TEXT NOT NULL DEFAULT '',       -- '60', '15', ...; never NULL, or UNIQUE would not hold
  push_id TEXT NOT NULL UNIQUE,        -- made from the four above: the same notice always has the same id
  text TEXT NOT NULL,                  -- what is pushed (it leaves the Mini)
  full TEXT NOT NULL,                  -- the whole line, for his own system DM on the hub
  class TEXT NOT NULL CHECK (class IN ('now','digest','silent')),
  critical INTEGER NOT NULL DEFAULT 0,
  send_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('waiting','sending','scheduled','sent','held','canceled','expired','shadow','failed')),
                                       -- held = hub/messages/attention.py said no to a push: it goes into the next digest
  at_service INTEGER NOT NULL DEFAULT 0,  -- 1 = the push service may hold it: a canceled row is withdrawn there too, until this is 0
  attempts INTEGER NOT NULL DEFAULT 0,
  sent_at TEXT,
  seq INTEGER,                         -- its line in Ayman's system DM; NULL = none yet
  ack TEXT CHECK (ack IN ('got_it','duplicate','wrong')),
  updated_at TEXT NOT NULL,
  last_error TEXT,
  UNIQUE (item_id, purpose, revision, slot)
);
CREATE INDEX item_outbox_state ON item_outbox(state, send_at);

CREATE TABLE item_actions (
  item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  act TEXT NOT NULL,
  target TEXT NOT NULL DEFAULT '',
  turn INTEGER NOT NULL DEFAULT 0,
  agent_id TEXT NOT NULL,
  claimed_at TEXT NOT NULL,
  result TEXT,
  UNIQUE (item_id, act, target)
);

-- a purged item cannot come back as new: only a hash of the id is kept
CREATE TABLE item_tombstones (
  key_hash TEXT PRIMARY KEY,           -- sha256 of source|outside_id
  day TEXT NOT NULL
);

CREATE TABLE item_changes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  at TEXT NOT NULL,
  actor TEXT NOT NULL,
  what TEXT NOT NULL                   -- short JSON
);
CREATE INDEX item_changes_item ON item_changes(item_id, id);

CREATE TABLE collectors (
  name TEXT PRIMARY KEY,               -- 'calendar', 'calendar:<label>', 'mail', ...
  on_since TEXT,                       -- NULL = switched off
  last_ok TEXT,
  cursor TEXT,
  alarm INTEGER NOT NULL DEFAULT 0,
  alarm_at TEXT
);
