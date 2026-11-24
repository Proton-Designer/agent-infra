-- TASK-150 (docs/80-agent-teams.md, docs/80-agent-teams-api.md): teams, members, directives, pipeline, blockers, files, runs.
CREATE TABLE teams (
  id TEXT PRIMARY KEY CHECK (id GLOB '[a-z]*' AND length(id) BETWEEN 2 AND 40),
  name TEXT NOT NULL,
  color TEXT NOT NULL DEFAULT 'blue',
  purpose TEXT,
  focus TEXT,
  kind TEXT NOT NULL DEFAULT 'claude_code' CHECK (kind IN ('claude_code','claude_cloud','external')),
  host TEXT NOT NULL,
  home_dir TEXT,
  room_id TEXT REFERENCES rooms(id),
  lead_agent_id TEXT,
  policies TEXT NOT NULL DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'provisioning' CHECK (status IN ('provisioning','running','paused','stopped','archived','failed')),
  created_by TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX idx_teams_name ON teams(lower(name)) WHERE status != 'archived';
CREATE INDEX idx_teams_host ON teams(host, status);

CREATE TABLE team_members (
  team_id TEXT NOT NULL REFERENCES teams(id),
  agent_id TEXT NOT NULL,                  -- reserved id; no FK: the provision run creates the identity
  role_title TEXT NOT NULL,
  role_key TEXT NOT NULL DEFAULT 'engineer',
  parent_agent_id TEXT,
  model TEXT NOT NULL,
  effort TEXT,
  position INTEGER NOT NULL DEFAULT 0,
  tmux_target TEXT,
  session_id TEXT,
  added_at TEXT NOT NULL,
  removed_at TEXT,
  PRIMARY KEY (team_id, agent_id)
);
CREATE INDEX idx_team_members_agent ON team_members(agent_id) WHERE removed_at IS NULL;

CREATE TABLE team_member_state (
  team_id TEXT NOT NULL,
  agent_id TEXT NOT NULL,
  state TEXT NOT NULL,
  ctx_pct INTEGER,
  working_on TEXT,
  host TEXT,
  last_active TEXT,
  reported_at TEXT NOT NULL,
  PRIMARY KEY (team_id, agent_id)
);

ALTER TABLE goals ADD COLUMN team_id TEXT REFERENCES teams(id);
ALTER TABLE goals ADD COLUMN definition_of_done TEXT;
ALTER TABLE goals ADD COLUMN details TEXT;
ALTER TABLE goals ADD COLUMN rank INTEGER NOT NULL DEFAULT 0;
ALTER TABLE goals ADD COLUMN created_by TEXT;
ALTER TABLE goals ADD COLUMN archived_at TEXT;
ALTER TABLE goals ADD COLUMN due_at TEXT;
UPDATE goals SET due_at = target_date WHERE target_date IS NOT NULL;
CREATE INDEX idx_goals_team ON goals(team_id);

CREATE TABLE goal_assignees (
  goal_id TEXT NOT NULL REFERENCES goals(id),
  agent_id TEXT,
  team_id TEXT,
  CHECK ((agent_id IS NULL) != (team_id IS NULL))
);
CREATE UNIQUE INDEX idx_goal_assignees ON goal_assignees(goal_id, coalesce(agent_id, ''), coalesce(team_id, ''));
CREATE INDEX idx_goal_assignees_agent ON goal_assignees(agent_id) WHERE agent_id IS NOT NULL;

-- tasks: add the `review` state (the CHECK cannot be altered in place) and the pipeline columns.
CREATE TABLE tasks_new (
  message_id TEXT PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
  state TEXT NOT NULL DEFAULT 'submitted' CHECK (state IN ('submitted','working','input_required','review','completed','failed','canceled')),
  assignee_id TEXT REFERENCES agents(id),
  claimed_at TEXT,
  updated_at TEXT NOT NULL,
  result_ref TEXT,
  goal_id TEXT REFERENCES goals(id),
  team_id TEXT REFERENCES teams(id),
  title TEXT,
  priority TEXT NOT NULL DEFAULT 'normal' CHECK (priority IN ('low','normal','high','urgent')),
  due_at TEXT,
  blocked_since TEXT
);
INSERT INTO tasks_new(message_id, state, assignee_id, claimed_at, updated_at, result_ref, goal_id)
  SELECT message_id, state, assignee_id, claimed_at, updated_at, result_ref, goal_id FROM tasks;
DROP TABLE tasks;
ALTER TABLE tasks_new RENAME TO tasks;
CREATE INDEX idx_tasks_state ON tasks(state);
CREATE INDEX idx_tasks_goal ON tasks(goal_id);
CREATE INDEX idx_tasks_team ON tasks(team_id, state);

CREATE TABLE task_blockers (
  id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL REFERENCES tasks(message_id) ON DELETE CASCADE,
  on_kind TEXT NOT NULL CHECK (on_kind IN ('agent','team','owner')),
  on_id TEXT NOT NULL,
  reason TEXT NOT NULL,
  created_by TEXT,
  created_at TEXT NOT NULL,
  resolved_at TEXT,
  resolved_by TEXT,
  notified_at TEXT,
  unblock_notified_at TEXT,
  voice_notified_at TEXT,
  voice_attempts INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX idx_task_blockers_open ON task_blockers(task_id) WHERE resolved_at IS NULL;
CREATE INDEX idx_task_blockers_on ON task_blockers(on_kind, on_id) WHERE resolved_at IS NULL;

CREATE TABLE team_files (
  id TEXT PRIMARY KEY,
  team_id TEXT NOT NULL REFERENCES teams(id),
  name TEXT NOT NULL,
  size INTEGER NOT NULL,
  sha256 TEXT NOT NULL,
  mime TEXT NOT NULL,
  path TEXT NOT NULL,
  uploaded_by TEXT,
  created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX idx_team_files_sha ON team_files(team_id, sha256);

CREATE TABLE team_links (
  id TEXT PRIMARY KEY,
  team_id TEXT NOT NULL REFERENCES teams(id),
  url TEXT NOT NULL,
  label TEXT NOT NULL,
  added_by TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX idx_team_links_team ON team_links(team_id);

CREATE TABLE provision_runs (
  id TEXT PRIMARY KEY,
  team_id TEXT NOT NULL REFERENCES teams(id),
  run_id TEXT NOT NULL,
  action TEXT NOT NULL,
  step TEXT NOT NULL,                      -- '_run' = the run header row
  state TEXT NOT NULL,
  detail TEXT,
  at TEXT NOT NULL
);
CREATE INDEX idx_provision_runs_run ON provision_runs(run_id, at);
CREATE INDEX idx_provision_runs_team ON provision_runs(team_id, at);

-- who created an agent (the team provisioner may only rotate/revoke agents it created)
ALTER TABLE agents ADD COLUMN created_by TEXT;
