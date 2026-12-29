-- SAGE-FACTS: what is true about Ayman and his ventures, people and places, with dates. Adds tables only.
-- Hub-owned state, not note bodies (ADR 0001 holds). Nothing here is read or written while facts_mode is off.

CREATE TABLE fact_subjects (
  id         TEXT PRIMARY KEY,
  name       TEXT NOT NULL,
  kind       TEXT NOT NULL CHECK (kind IN ('self','venture','person','place','project','other')),
  created_at TEXT NOT NULL,
  created_by TEXT NOT NULL
);
-- every name a subject goes by. `norm` = letters and digits only (hub/facts/words.py key), so "Home Base" = "home-base"
CREATE TABLE fact_aliases (
  norm       TEXT PRIMARY KEY,
  label      TEXT NOT NULL,
  subject_id TEXT NOT NULL REFERENCES fact_subjects(id) ON DELETE CASCADE,
  created_at TEXT NOT NULL
);
CREATE INDEX idx_fact_aliases_subject ON fact_aliases(subject_id);

-- current, scheduled (starts later) and claims (a guess or a stranger's word: 30 days, never shown as a fact)
CREATE TABLE facts (
  id         TEXT PRIMARY KEY,
  subject_id TEXT NOT NULL REFERENCES fact_subjects(id) ON DELETE CASCADE,
  attribute  TEXT NOT NULL,
  value      TEXT NOT NULL,
  category   TEXT NOT NULL,
  kind       TEXT NOT NULL,
  source     TEXT NOT NULL,
  state      TEXT NOT NULL CHECK (state IN ('current','scheduled','claim')),
  quote      TEXT NOT NULL DEFAULT '',     -- his exact words, or what the source says
  said_by    TEXT NOT NULL,                -- hub agent id that brought it ('ayman' = himself)
  message_id TEXT,                         -- the hub message the quote stands in, if any
  said_at    TEXT NOT NULL,                -- when the source SAID it
  valid_from TEXT,
  valid_to   TEXT,
  check_by   TEXT,                         -- NULL = never asked about by age
  unconfirmed_since TEXT,                  -- set by the nightly run once check_by has passed
  asked_at   TEXT,                         -- last time a digest asked about it (not again for 14 days)
  created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX uq_facts_current ON facts(subject_id, attribute) WHERE state = 'current';
CREATE INDEX idx_facts_state ON facts(state, valid_from);

-- replaced or ended. Its own table, so no normal read can mix old with new
CREATE TABLE fact_history (
  id         TEXT PRIMARY KEY,
  subject_id TEXT NOT NULL REFERENCES fact_subjects(id) ON DELETE CASCADE,
  attribute  TEXT NOT NULL,
  value      TEXT NOT NULL,
  category   TEXT NOT NULL,
  kind       TEXT NOT NULL,
  source     TEXT NOT NULL,
  quote      TEXT NOT NULL DEFAULT '',
  said_by    TEXT NOT NULL,
  message_id TEXT,
  said_at    TEXT NOT NULL,
  valid_from TEXT,
  valid_to   TEXT,
  ended_at   TEXT NOT NULL,                -- when it stopped being current (or, for a late old statement, was filed)
  why        TEXT NOT NULL,                -- replaced | ended | late | undone
  created_at TEXT NOT NULL
);
CREATE INDEX idx_fact_history_subject ON fact_history(subject_id, attribute, ended_at);
-- history older than 12 months, folded into one line a year
CREATE TABLE fact_years (
  subject_id TEXT NOT NULL REFERENCES fact_subjects(id) ON DELETE CASCADE,
  year       INTEGER NOT NULL,
  line       TEXT NOT NULL,
  PRIMARY KEY (subject_id, year)
);

-- one question to him: an unknown name, a clash, a sensitive relay, a missing end date, or a fact past its check date
CREATE TABLE fact_questions (
  id         TEXT PRIMARY KEY,
  topic      TEXT NOT NULL,                -- what makes it the same question again (e.g. name:<norm>, clash:<subject>:<attribute>)
  why        TEXT NOT NULL CHECK (why IN ('name','clash','sensitive','end_date','speaker','check')),
  subject_id TEXT REFERENCES fact_subjects(id) ON DELETE CASCADE,
  fact_id    TEXT REFERENCES facts(id) ON DELETE CASCADE,
  statement  TEXT NOT NULL DEFAULT '{}',   -- JSON: the statement that waits for the answer
  created_at TEXT NOT NULL,
  asked_at   TEXT,
  closed_at  TEXT,
  answer     TEXT
);
CREATE UNIQUE INDEX uq_fact_questions_open ON fact_questions(topic) WHERE closed_at IS NULL;

-- every change, so the next digest can show it and he can undo it
CREATE TABLE fact_changes (
  id         TEXT PRIMARY KEY,
  subject_id TEXT NOT NULL REFERENCES fact_subjects(id) ON DELETE CASCADE,
  attribute  TEXT NOT NULL,
  before     TEXT,                         -- JSON of the row that was current, NULL = none
  after      TEXT,                         -- JSON of the row that is current now, NULL = ended
  at         TEXT NOT NULL,
  shown_at   TEXT,
  undone_at  TEXT
);
CREATE INDEX idx_fact_changes_at ON fact_changes(at);

-- "forget X": only a hash of the name, so an old chat imported later cannot bring it back
CREATE TABLE fact_forgotten (
  norm_hash TEXT PRIMARY KEY,
  at        TEXT NOT NULL
);
-- the card as it was last built: what agents get when a build is refused or not due
CREATE TABLE fact_cards (
  id       INTEGER PRIMARY KEY CHECK (id = 1),
  text     TEXT NOT NULL,
  hash     TEXT NOT NULL,
  built_at TEXT NOT NULL
);
-- which session of which agent already got which card (sent once with its first reply, again when it changed)
CREATE TABLE fact_card_sent (
  session_key TEXT PRIMARY KEY,
  hash        TEXT NOT NULL,
  at          TEXT NOT NULL
);

INSERT INTO fact_subjects(id, name, kind, created_at, created_by)
VALUES ('ayman', 'Ayman', 'self', strftime('%Y-%m-%dT%H:%M:%fZ','now'), 'system');
INSERT INTO fact_aliases(norm, label, subject_id, created_at)
VALUES ('ayman', 'Ayman', 'ayman', strftime('%Y-%m-%dT%H:%M:%fZ','now'));
