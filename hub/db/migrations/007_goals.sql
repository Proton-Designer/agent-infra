-- Control Center CC-1 (docs/70-control-center.md section 5): goals, tasks.goal_id, ui_acks.
CREATE TABLE goals (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  why TEXT,
  owner_id TEXT REFERENCES agents(id),
  status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','paused','done','dropped')),
  target_date TEXT,
  brain_refs TEXT NOT NULL DEFAULT '[]',   -- JSON list of Drive file ids (pointers only, never note text)
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX idx_goals_status ON goals(status);

ALTER TABLE tasks ADD COLUMN goal_id TEXT REFERENCES goals(id);
CREATE INDEX idx_tasks_goal ON tasks(goal_id);

-- "I have seen this" marks for the owner's console inbox (an #ops alert, an inbox item). Owner-only.
CREATE TABLE ui_acks (
  owner_id TEXT NOT NULL REFERENCES agents(id),
  kind TEXT NOT NULL,
  ref TEXT NOT NULL,
  acked_at TEXT NOT NULL,
  PRIMARY KEY (owner_id, kind, ref)
);
