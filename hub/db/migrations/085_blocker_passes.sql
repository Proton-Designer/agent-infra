-- NIGHT-4 (item 19): what the second pass found about one wait on the owner. One row per blocker, so it is looked at once and
-- tried once. state: sorted (shown to him) | trying (an agent has it first; not shown in mode on) | tried (it did not end it) | solved.
CREATE TABLE blocker_passes (
  blocker_id TEXT PRIMARY KEY REFERENCES task_blockers(id) ON DELETE CASCADE,
  task_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('sign_in','money','at_a_machine','decision','try_it','an_agent_can')),
  level TEXT NOT NULL CHECK (level IN ('now','today','whenever')),
  minutes INTEGER,
  who TEXT,
  try_what TEXT,
  state TEXT NOT NULL DEFAULT 'sorted' CHECK (state IN ('sorted','trying','tried','solved')),
  attempt_task TEXT,
  attempt_until TEXT,
  tried_note TEXT,
  read_by TEXT NOT NULL CHECK (read_by IN ('haiku','words')),
  at TEXT NOT NULL
);
CREATE INDEX idx_blocker_passes_attempt ON blocker_passes(attempt_task) WHERE attempt_task IS NOT NULL;
