-- BOARD D: what the sorter did. Only adds tables; nothing writes them while sorter_mode is off. No words of a message are in any
-- of them: a sender, one line in other words, and ids. No foreign keys: a domain, project or source that goes takes no row along
-- (hub/sorter/service.forget_source deletes what was stored of a source).
CREATE TABLE sort_batches (
  id TEXT PRIMARY KEY,
  state TEXT NOT NULL CHECK (state IN ('running','done','failed','expired')),
  started_at TEXT NOT NULL,
  ended_at TEXT,
  lease_until TEXT NOT NULL,           -- a running one past this died: its pointers are given back
  conversations INTEGER NOT NULL DEFAULT 0,
  messages INTEGER NOT NULL DEFAULT 0,
  results INTEGER NOT NULL DEFAULT 0,
  result_code TEXT,                    -- our own code word
  account TEXT NOT NULL DEFAULT '',    -- the name of the Claude config folder, never anything in it
  tokens_in INTEGER,                   -- as the session itself reported it, cached ones included; NULL = it did not say
  tokens_out INTEGER,
  seconds REAL                         -- how long the session ran
);
CREATE INDEX sort_batches_running ON sort_batches(state, lease_until);

CREATE TABLE sort_results (
  id TEXT PRIMARY KEY,
  batch_id TEXT NOT NULL,
  source_id TEXT NOT NULL,
  thread_id TEXT NOT NULL,
  outside_ids TEXT NOT NULL,           -- JSON list: one row per conversation and stretch
  verdict TEXT NOT NULL CHECK (verdict IN ('task','context','skip','unclear')),
  domain_id TEXT,
  project_id TEXT,
  new_project TEXT CHECK (new_project IS NULL OR length(new_project) <= 60),
  summary TEXT NOT NULL CHECK (length(summary) <= 160),
  why TEXT NOT NULL CHECK (length(why) <= 120),
  sure INTEGER NOT NULL CHECK (sure IN (0,1)),
  guesses TEXT NOT NULL DEFAULT '[]',  -- JSON list of domain ids
  categories TEXT NOT NULL DEFAULT '[]',
  sender TEXT NOT NULL DEFAULT '' CHECK (length(sender) <= 120),
  landed INTEGER NOT NULL DEFAULT 0 CHECK (landed IN (0,1)),  -- 0: the trial, or a skip: nothing was made of it
  at TEXT NOT NULL,                    -- the newest message of the stretch
  sorted_at TEXT NOT NULL,
  mark TEXT CHECK (mark IN ('right','wrong')),  -- his word on it (part F)
  marked_at TEXT
);
CREATE INDEX sort_results_thread ON sort_results(source_id, thread_id, sorted_at);
CREATE INDEX sort_results_sorted ON sort_results(sorted_at, verdict);

-- his corrections, shown to the sorter the next time
CREATE TABLE sort_examples (
  id TEXT PRIMARY KEY,
  result_id TEXT NOT NULL,
  source_id TEXT NOT NULL,
  about TEXT NOT NULL CHECK (length(about) <= 160),  -- the summary's words, not the message's
  domain_id TEXT,
  project_id TEXT,
  owner_kind TEXT CHECK (owner_kind IN ('agent','team','me')),
  owner_id TEXT,
  at TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0,1))
);
CREATE INDEX sort_examples_newest ON sort_examples(active, at);
