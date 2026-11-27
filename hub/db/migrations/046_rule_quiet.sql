-- Agents a wake was withheld from by rule quiet_hours_no_wakes. No wake is kept: when the rule no longer holds, the hub
-- looks at what is unread and wakes the agent once. A hub restart during quiet therefore loses nothing.
CREATE TABLE rule_quiet_agents (
  agent_id TEXT PRIMARY KEY,
  since TEXT NOT NULL
);
