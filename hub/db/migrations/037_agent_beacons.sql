-- TASK-232: what an agent's own Claude Code hooks last saw it do. A state word and times, no content. One row per agent.
-- `at` = the newest beacon (hub clock), `since` = when this state began, `card_message_id` = the #ops notice raised for a long
-- permission wait (NULL = none open).
CREATE TABLE agent_beacons (
  agent_id TEXT PRIMARY KEY REFERENCES agents(id),
  state TEXT NOT NULL CHECK (state IN ('working','idle','blocked_permission','stopped')),
  at TEXT NOT NULL,
  since TEXT NOT NULL,
  card_message_id TEXT
);
