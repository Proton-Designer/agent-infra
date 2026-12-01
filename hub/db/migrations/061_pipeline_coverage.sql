-- PIPELINE-DERIVE step 8: coverage on every team and machine.
-- who made a commit on main (the git hook tells the hub; the git author is always the owner, so it says nothing)
CREATE TABLE commit_agents (
  sha TEXT PRIMARY KEY,
  agent_id TEXT NOT NULL,
  at TEXT NOT NULL
);
-- repositories sessions work in, and whether the pipeline git hooks are there
CREATE TABLE pipeline_repos (
  repo TEXT NOT NULL,
  machine TEXT NOT NULL DEFAULT '',
  branch TEXT NOT NULL DEFAULT '',   -- checked out in the main folder when reported
  agent_id TEXT NOT NULL,
  hooks TEXT NOT NULL CHECK (hooks IN ('ok','missing')),
  at TEXT NOT NULL,
  PRIMARY KEY (repo, machine)
);
