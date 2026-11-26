-- TASK-210 part B: a holder asks (and gets an answer), reports with evidence, and the creator or Ayman accepts or sends back.
-- The *_message_id columns are the outbox mark: NULL = still to be sent (the teams sweep retries), so nothing is lost or repeated.
CREATE TABLE goal_questions (
  id TEXT PRIMARY KEY,
  goal_id TEXT NOT NULL REFERENCES goals(id) ON DELETE CASCADE,
  version INTEGER NOT NULL,
  asked_by TEXT NOT NULL,
  questions TEXT NOT NULL,               -- JSON list: text written by the agent (data)
  assumptions TEXT,
  asked_at TEXT NOT NULL,
  answer TEXT,
  answered_by TEXT,
  answered_at TEXT,
  answer_message_id TEXT
);
CREATE INDEX goal_questions_goal ON goal_questions(goal_id, asked_at);
CREATE TABLE goal_reports (
  id TEXT PRIMARY KEY,
  goal_id TEXT NOT NULL REFERENCES goals(id) ON DELETE CASCADE,
  version INTEGER NOT NULL,
  reporter TEXT NOT NULL,
  items TEXT NOT NULL,                   -- JSON [{criterion, met, evidence}]
  summary TEXT NOT NULL,
  at TEXT NOT NULL,
  decision TEXT CHECK (decision IN ('accepted','sent_back','replaced')),
  decided_by TEXT,
  decided_at TEXT,
  note TEXT,
  decision_message_id TEXT
);
CREATE INDEX goal_reports_goal ON goal_reports(goal_id, at);
ALTER TABLE goals ADD COLUMN overdue_reminded_at TEXT;
-- F6: files dropped on the New Directive form. Uploaded first (goal_id NULL), claimed by the create that names them, in its transaction.
CREATE TABLE goal_files (
  id TEXT PRIMARY KEY,
  goal_id TEXT REFERENCES goals(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  size INTEGER NOT NULL,
  sha256 TEXT NOT NULL,
  mime TEXT NOT NULL,
  uploaded_by TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX goal_files_goal ON goal_files(goal_id, created_at);
