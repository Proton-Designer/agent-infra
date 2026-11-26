-- TASK-234: one row per (message addressed to an agent, that agent) still unread, with the escalation rung it is on. Ids and times
-- only. `fired` lists the rungs already taken (each once); `done_at` = read, replied to, or the agent is gone.
CREATE TABLE ladder_items (
  seq INTEGER NOT NULL,
  agent_id TEXT NOT NULL,
  sender_id TEXT NOT NULL,
  created_at TEXT NOT NULL,
  rung INTEGER NOT NULL,
  fired TEXT NOT NULL,
  due_at TEXT,
  done_at TEXT,
  PRIMARY KEY (seq, agent_id)
);
CREATE INDEX ladder_items_open ON ladder_items(done_at, due_at);
-- a tmux doorbell the team host is asked to ring; one per agent, handed out once
CREATE TABLE ladder_doorbells (
  agent_id TEXT PRIMARY KEY,
  requested_at TEXT NOT NULL,
  sent_at TEXT
);
