-- EVIDENCE-GATES P1: a mode per gate (and per agent), and what each gate did or would have done.
CREATE TABLE gate_modes (
  gate       TEXT NOT NULL,
  agent_id   TEXT NOT NULL DEFAULT '',   -- '' = every agent without a row of its own
  mode       TEXT NOT NULL CHECK (mode IN ('off','observe','enforce')),
  updated_by TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (gate, agent_id)
);
CREATE TABLE gate_events (
  id       TEXT PRIMARY KEY,
  at       TEXT NOT NULL,
  gate     TEXT NOT NULL,
  agent_id TEXT NOT NULL,
  scope    TEXT NOT NULL,                 -- the session, else the task, else the day: what the two-block escape counts in
  task_id  TEXT,
  outcome  TEXT NOT NULL CHECK (outcome IN ('would_block','blocked','escaped')),
  reason   TEXT NOT NULL
);
CREATE INDEX gate_events_scope ON gate_events(gate, agent_id, scope);
CREATE INDEX gate_events_at ON gate_events(at);
CREATE INDEX gate_events_task ON gate_events(task_id);
