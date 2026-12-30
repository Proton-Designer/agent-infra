-- BOARD A: what Ayman's things are about, who owns each, and what counts as important. Only adds tables; nothing reads them while
-- board_mode and sorter_mode are off. Written by him alone.
CREATE TABLE domains (
  id TEXT PRIMARY KEY,
  parent_id TEXT REFERENCES domains(id) ON DELETE CASCADE,   -- a part of a domain; parts have no parts (hub/domains)
  name TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 60),
  description TEXT NOT NULL DEFAULT '' CHECK (length(description) <= 200),  -- Haiku reads it
  position INTEGER NOT NULL DEFAULT 0,
  own_owners INTEGER NOT NULL DEFAULT 0 CHECK (own_owners IN (0,1)),  -- 0 = a part: same as its domain; a domain: not decided
  auto INTEGER NOT NULL DEFAULT 0 CHECK (auto IN (0,1)),     -- 1 = a sorted task goes to the owner by itself
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX domains_name ON domains(COALESCE(parent_id,''), lower(name));

-- domain_id '' = "Haiku isn't sure". No foreign key for that one row: hub/domains deletes a domain's owners itself
CREATE TABLE domain_owners (
  domain_id TEXT NOT NULL,
  position INTEGER NOT NULL,                                 -- 0 leads
  owner_kind TEXT NOT NULL CHECK (owner_kind IN ('agent','team','me')),
  owner_id TEXT NOT NULL,
  PRIMARY KEY (domain_id, position),
  UNIQUE (domain_id, owner_kind, owner_id)
);

-- the built-in three keep their values where the collectors read them (hub_state collect_*); here only their effect
CREATE TABLE board_categories (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 60),
  what TEXT NOT NULL DEFAULT '' CHECK (length(what) <= 200),
  effect TEXT NOT NULL CHECK (effect IN ('night','now','board','digest')),
  entries TEXT NOT NULL DEFAULT '[]',                        -- JSON list
  builtin TEXT UNIQUE CHECK (builtin IN ('critical','named','words')),
  position INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX board_categories_name ON board_categories(lower(name));
