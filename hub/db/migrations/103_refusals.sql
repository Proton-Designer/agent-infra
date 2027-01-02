-- Item 41: a turn that the model itself ended as a refusal. Facts only, never a word of the conversation. One row per refusal:
-- the host tells it again with each report until it is known here. `settled`: nothing is left to do about it.
CREATE TABLE refusals (
  id TEXT PRIMARY KEY,
  agent_id TEXT NOT NULL,
  team_id TEXT NOT NULL,
  task_id TEXT,
  model TEXT NOT NULL,
  kind TEXT NOT NULL,
  at TEXT NOT NULL,
  blocker_id TEXT,
  settled INTEGER NOT NULL DEFAULT 0 CHECK (settled IN (0,1)),
  UNIQUE (agent_id, at)
);
CREATE INDEX idx_refusals_task ON refusals(task_id) WHERE task_id IS NOT NULL;
-- One press of "Give it to another model" (Ayman, or the card's lead) and what came back. One per blocker.
CREATE TABLE other_model_answers (
  blocker_id TEXT PRIMARY KEY REFERENCES task_blockers(id) ON DELETE CASCADE,
  task_id TEXT NOT NULL,
  pressed_by TEXT NOT NULL,
  pressed_at TEXT NOT NULL,
  model TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'asked' CHECK (state IN ('asked','answered','failed')),
  attachment_id TEXT,
  answered_at TEXT
);
CREATE INDEX idx_other_model_answers_task ON other_model_answers(task_id);
