-- TASK-224: how many bytes each message-reading tool result costs each agent (numbers only, no content); pruned after 30 days.
CREATE TABLE comms_stats (
  at TEXT NOT NULL,
  agent_id TEXT NOT NULL,
  tool TEXT NOT NULL,
  bytes INTEGER NOT NULL,
  messages INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX comms_stats_at ON comms_stats(at);
