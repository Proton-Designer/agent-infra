-- 012: agent aliases (TASK-121): a short name that resolves to an agent id wherever an agent is NAMED (DM target, mentions, whois,
-- verify_agent, GET /v1/agents/{id}). Aliases share the agent-id namespace: an alias can never equal a real agent id and a new agent id
-- can never equal an alias (checked in hub/agents/alias.py and service._insert_agent). Sender identity is always the real id.
CREATE TABLE agent_aliases (
  alias TEXT PRIMARY KEY,
  agent_id TEXT NOT NULL REFERENCES agents(id),
  created_at TEXT NOT NULL
);
CREATE INDEX idx_agent_aliases_agent ON agent_aliases(agent_id);
