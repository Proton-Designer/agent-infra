-- BOARD B: what a project (a row of `goals`) has that a directive does not. Only adds tables; a directive without a row here is a
-- project without a domain. No mail, chat or file body is ever stored here: a one-line summary and ids.
CREATE TABLE project_info (
  goal_id TEXT PRIMARY KEY REFERENCES goals(id) ON DELETE CASCADE,
  domain_id TEXT REFERENCES domains(id) ON DELETE SET NULL,
  mine INTEGER NOT NULL DEFAULT 0 CHECK (mine IN (0,1,2)),   -- Ayman is an owner: 1 = after the others, 2 = he leads
  inherited INTEGER NOT NULL DEFAULT 0 CHECK (inherited IN (0,1)),  -- the owners came from the domain
  unclear INTEGER NOT NULL DEFAULT 0 CHECK (unclear IN (0,1)),
  guesses TEXT NOT NULL DEFAULT '[]',                        -- JSON list of domain ids
  summary TEXT NOT NULL DEFAULT '' CHECK (length(summary) <= 200),
  summary_by TEXT NOT NULL DEFAULT '',                       -- 'ayman', an agent id or 'sorter'
  found_by TEXT NOT NULL DEFAULT '',
  deleted_at TEXT,
  updated_at TEXT NOT NULL
);
CREATE INDEX project_info_domain ON project_info(domain_id);

-- which message belongs to which project: ids, and one line in outside words
CREATE TABLE project_things (
  goal_id TEXT NOT NULL REFERENCES goals(id) ON DELETE CASCADE,
  source_id TEXT NOT NULL,
  outside_id TEXT NOT NULL,
  item_id TEXT,                          -- the board item made for it, if any (no FK: items are purged on their own)
  line TEXT NOT NULL DEFAULT '' CHECK (length(line) <= 200),
  at TEXT NOT NULL,
  UNIQUE (source_id, outside_id)
);
CREATE INDEX project_things_goal ON project_things(goal_id);
CREATE INDEX project_things_item ON project_things(item_id);

-- what Ayman pressed, for history and Undo: ids and states only
CREATE TABLE project_changes (
  id TEXT PRIMARY KEY,
  goal_id TEXT NOT NULL REFERENCES goals(id) ON DELETE CASCADE,
  at TEXT NOT NULL,
  by TEXT NOT NULL,
  what TEXT NOT NULL,
  before TEXT NOT NULL,                  -- JSON: as it was
  after TEXT NOT NULL,                   -- JSON: as the press left it; Undo only while it is still so
  undone_at TEXT
);
CREATE INDEX project_changes_goal ON project_changes(goal_id);

-- what the asking agent brings with a question (its own text: data)
CREATE TABLE ask_details (
  ask_id TEXT PRIMARY KEY REFERENCES owner_asks(id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('decide','answer','review','do')),
  points TEXT NOT NULL DEFAULT '[]',
  effects TEXT NOT NULL DEFAULT '[]',
  look TEXT NOT NULL DEFAULT '[]',
  steps TEXT NOT NULL DEFAULT '[]',
  links TEXT NOT NULL DEFAULT '[]',
  otherwise TEXT NOT NULL DEFAULT ''
);
