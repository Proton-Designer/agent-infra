-- WAKE-LIBRARIAN: a wake held back (the agent was only seen recently, or is working) survives a hub restart. One row per agent;
-- `data` holds counts, room labels, sender ids and message seqs only, never content.
CREATE TABLE wake_held (
  agent_id TEXT PRIMARY KEY,
  due REAL NOT NULL,
  data TEXT NOT NULL
);
