-- TASK-243: the decision ledger of a hub task: short lines in the author's own words, append-only. A line is never edited or
-- deleted by an agent; superseding it only records which line replaced it. `message_id` is the hub-written decision message.
CREATE TABLE task_ledger (
  id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL REFERENCES tasks(message_id) ON DELETE CASCADE,
  line_type TEXT NOT NULL CHECK (line_type IN ('DECISION','ASSUMPTION','OPEN','RESOLVED')),
  text TEXT NOT NULL,
  author_id TEXT NOT NULL REFERENCES agents(id),
  at TEXT NOT NULL,
  supersedes TEXT REFERENCES task_ledger(id),
  superseded_by TEXT,
  message_id TEXT
);
CREATE INDEX idx_task_ledger_task ON task_ledger(task_id, superseded_by);
CREATE INDEX idx_task_ledger_message ON task_ledger(message_id);
