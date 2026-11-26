-- TASK-213: how long each agent's recent turns took, so a sender whose message is queued behind a turn can be told roughly how
-- long. Ids and times only. A row is open (ended_at NULL) while the agent is busy; one open row per agent.
CREATE TABLE agent_turns (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  agent_id TEXT NOT NULL,
  started_at TEXT NOT NULL,
  ended_at TEXT
);
CREATE INDEX idx_turns_agent ON agent_turns(agent_id, id);
