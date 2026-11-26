-- TASK-237: quota-aware delivery. Percentages and times only, no content.
-- `agent_usage` = the newest plan-usage reading per agent (its own status line, or its team host's).
CREATE TABLE agent_usage (
  agent_id TEXT PRIMARY KEY REFERENCES agents(id),
  five_hour_pct REAL,
  five_hour_resets_at TEXT,
  seven_day_pct REAL,
  seven_day_resets_at TEXT,
  captured_at TEXT NOT NULL
);
-- One row per (recipient, message) held back until the recipient's usage window resets. `released_at` NULL = still held;
-- `notice_seq` = the hub's own message that told the recipient it was released.
CREATE TABLE quota_holds (
  agent_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  message_id TEXT NOT NULL,
  sender_id TEXT NOT NULL,
  release_at TEXT NOT NULL,
  created_at TEXT NOT NULL,
  released_at TEXT,
  notice_seq INTEGER,
  PRIMARY KEY (agent_id, seq)
);
CREATE INDEX quota_holds_seq ON quota_holds(seq);
CREATE INDEX quota_holds_waiting ON quota_holds(release_at) WHERE released_at IS NULL;
