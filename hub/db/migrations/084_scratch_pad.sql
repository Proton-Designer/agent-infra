-- NIGHT-3: the scratch pad on Home. Ayman's own notes, where each one went, and what was corrected. Only adds tables.
CREATE TABLE scratch_notes (
  id TEXT PRIMARY KEY,
  text TEXT NOT NULL CHECK (length(text) BETWEEN 1 AND 4000),
  state TEXT NOT NULL DEFAULT 'waiting'
    CHECK (state IN ('waiting','held','routing','sent','ask','kept','removed')),
  created_at TEXT NOT NULL,
  changed_at TEXT NOT NULL,
  send_at TEXT NOT NULL,               -- when it is handed over; an edit moves it
  attempts INTEGER NOT NULL DEFAULT 0,
  said TEXT NOT NULL DEFAULT ''        -- our own words: why it still waits, or why it is a question
);
CREATE INDEX scratch_notes_due ON scratch_notes(state, send_at);

-- what was made of a note: one row per task (a note can hold several)
CREATE TABLE scratch_routes (
  id TEXT PRIMARY KEY,
  note_id TEXT NOT NULL REFERENCES scratch_notes(id) ON DELETE CASCADE,
  title TEXT NOT NULL CHECK (length(title) <= 60),
  details TEXT NOT NULL DEFAULT '',
  chosen TEXT NOT NULL DEFAULT '',     -- team:<id>, agent:<id> or me; '' = a question for Ayman
  project_id TEXT,
  guesses TEXT NOT NULL DEFAULT '[]',  -- JSON list of the same, the likeliest first
  why TEXT NOT NULL DEFAULT '',
  by TEXT NOT NULL DEFAULT 'haiku' CHECK (by IN ('haiku','ayman')),
  task_id TEXT,
  state TEXT NOT NULL CHECK (state IN ('new','sent','ask','undone')),
  at TEXT NOT NULL
);
CREATE INDEX scratch_routes_note ON scratch_routes(note_id, at);

-- Ayman's corrections and answers: shown to Haiku the next time it sees something like it
CREATE TABLE scratch_lessons (
  id TEXT PRIMARY KEY,
  route_id TEXT NOT NULL UNIQUE,       -- the last word on one route is the one that counts
  about TEXT NOT NULL CHECK (length(about) <= 300),
  was TEXT NOT NULL DEFAULT '',        -- what Haiku had chosen; '' = it asked
  chosen TEXT NOT NULL,
  project_id TEXT,
  at TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0,1))
);
CREATE INDEX scratch_lessons_newest ON scratch_lessons(active, at);
