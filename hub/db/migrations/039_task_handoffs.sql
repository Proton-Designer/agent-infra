-- TASK-233: the latest structured handoff of a task, written by its assignee: capped one-line items (goal, decisions, files, next
-- steps). Never message or note bodies. One row per task; a rewrite replaces it.
CREATE TABLE task_handoffs (
  task_id TEXT PRIMARY KEY REFERENCES tasks(message_id) ON DELETE CASCADE,
  author_id TEXT NOT NULL REFERENCES agents(id),
  goal TEXT NOT NULL,
  decisions TEXT NOT NULL,
  files TEXT NOT NULL,
  next_steps TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
