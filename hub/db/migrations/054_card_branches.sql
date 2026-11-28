-- PIPELINE-TRUTH B: which card a branch's work belongs to. task_id NULL = its member was told once that it has no card.
CREATE TABLE card_branches (
  repo TEXT NOT NULL,
  branch TEXT NOT NULL,
  task_id TEXT,
  agent_id TEXT NOT NULL,
  tip TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (repo, branch)
);
CREATE INDEX card_branches_task ON card_branches(task_id);
-- every commit seen on a bound branch, with its patch id (a cherry-pick keeps the patch id, not the sha)
CREATE TABLE card_commits (
  sha TEXT PRIMARY KEY,
  patch_id TEXT NOT NULL DEFAULT '',
  task_id TEXT NOT NULL,
  at TEXT NOT NULL
);
