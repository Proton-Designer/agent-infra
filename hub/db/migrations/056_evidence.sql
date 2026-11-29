-- EVIDENCE-GATES P2: what an agent's own tools reported: the commands it ran with their outcome, and when it changed files.
CREATE TABLE evidence (
  id        TEXT PRIMARY KEY,           -- hash of the row: a replayed spool lands once
  agent_id  TEXT NOT NULL,
  session   TEXT NOT NULL DEFAULT '',
  kind      TEXT NOT NULL CHECK (kind IN ('cmd','edit')),
  cmd       TEXT NOT NULL DEFAULT '',   -- one line, credentials masked by the sender
  exit_code INTEGER,                    -- NULL: unknown (a background command)
  repo      TEXT NOT NULL DEFAULT '',   -- the working tree
  head      TEXT NOT NULL DEFAULT '',
  dirty     INTEGER NOT NULL DEFAULT 0,
  at        TEXT NOT NULL
);
CREATE INDEX evidence_agent ON evidence(agent_id, at);
CREATE INDEX evidence_old ON evidence(at);
CREATE INDEX evidence_session ON evidence(agent_id, session, at);
