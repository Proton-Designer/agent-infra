-- RM-6 step 1: who may sleep when idle. A row says it for one agent or for one team; the agent's own row wins; no row at all means
-- "sleeps when idle". Nothing sleeps yet: this only decides what the practice log says.
CREATE TABLE sleep_settings (
  kind TEXT NOT NULL CHECK (kind IN ('agent','team')),
  id TEXT NOT NULL,
  mode TEXT NOT NULL CHECK (mode IN ('always','sleeps')),
  set_by TEXT NOT NULL,
  set_at TEXT NOT NULL,
  PRIMARY KEY (kind, id)
);
-- Ayman's first values (31 Dec 2026): Jarvis, the Brain librarian and the first Agent Hub team are always on.
INSERT INTO sleep_settings (kind, id, mode, set_by, set_at) VALUES
  ('agent', 'jarvis-mini', 'always', 'ayman', '2027-01-01T03:00:00.000Z'),
  ('agent', 'jarvis-orch', 'always', 'ayman', '2027-01-01T03:00:00.000Z'),
  ('agent', 'librarian', 'always', 'ayman', '2027-01-01T03:00:00.000Z'),
  ('team', 'agent-hub', 'always', 'ayman', '2027-01-01T03:00:00.000Z');
-- The practice log: one line when a member's answer changes, and every 10 minutes while it does not. Kept 7 days.
CREATE TABLE sleep_practice (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at TEXT NOT NULL,
  agent_id TEXT NOT NULL,
  would INTEGER NOT NULL,
  why TEXT NOT NULL,
  quiet_s INTEGER
);
CREATE INDEX sleep_practice_agent ON sleep_practice(agent_id, id);
CREATE INDEX sleep_practice_at ON sleep_practice(at);
