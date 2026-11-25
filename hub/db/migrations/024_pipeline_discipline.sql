-- TASK-188: the team pipeline is mandatory. One row per (team, member) that is ACTIVE but has no open pipeline task assigned.
-- `since` = the first sweep that saw it (cleared when the member is tracked or goes quiet); `last_nudge_at` rate-limits the one
-- content-free reminder DM from `system`. No message content is stored here.
CREATE TABLE pipeline_untracked (
  team_id TEXT NOT NULL,
  agent_id TEXT NOT NULL,
  since TEXT NOT NULL,
  last_nudge_at TEXT,
  PRIMARY KEY (team_id, agent_id)
);
