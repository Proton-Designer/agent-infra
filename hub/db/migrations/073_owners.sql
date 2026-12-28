-- SAGE-OWNERS: which agent takes an item, turn by turn. Only adds tables; nothing writes them until owners_mode is set.
CREATE TABLE item_routes (
  area TEXT NOT NULL,                  -- '*' = every area without a list of its own; recordings always use 'calls'
  position INTEGER NOT NULL,
  agent_id TEXT NOT NULL REFERENCES agents(id),
  can TEXT NOT NULL DEFAULT '[]',      -- JSON list: what the agent can do, e.g. ["mail","calendar"]
  PRIMARY KEY (area, position),
  UNIQUE (area, agent_id)
);

-- item_id is no foreign key: when two items are merged, the turns of the one that goes move to the one that stays
CREATE TABLE item_turns (
  item_id TEXT NOT NULL,
  turn INTEGER NOT NULL,
  agent_id TEXT NOT NULL,
  purpose TEXT NOT NULL DEFAULT 'work' CHECK (purpose IN ('work','second','shadow')),
  asked_as TEXT NOT NULL UNIQUE,       -- '<item id>:<turn>' as the agent was told it: still valid after a merge
  needs TEXT NOT NULL DEFAULT '[]',    -- JSON list: what the item needs, for the next owner
  given_at TEXT NOT NULL,
  accept_by TEXT NOT NULL,
  accepted_at TEXT,
  finish_by TEXT,
  token_hash TEXT,                     -- sha256; the token itself is shown once
  ended_at TEXT,                       -- NULL = the live turn of its item
  result TEXT CHECK (result IN ('accepted','missed','finished','expired','refused','skipped_down','skipped_cannot',
                                'withdrawn')),
  PRIMARY KEY (item_id, turn)
);
CREATE INDEX item_turns_live ON item_turns(item_id) WHERE ended_at IS NULL;

CREATE TABLE item_outages (
  agent_id TEXT PRIMARY KEY,
  since TEXT NOT NULL,
  alerted_at TEXT                      -- one alert per outage
);
