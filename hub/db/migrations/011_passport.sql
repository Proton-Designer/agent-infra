-- 011: the agent passport (TASK-105): a public verification number (AH-XXXX-XXXX, HMAC of the agent id under a server secret kept in
-- hub_state), the lifetime class, the owner and the agent's own one-line purpose; the type is a template id (hub/agents/passport.py).
ALTER TABLE agents ADD COLUMN passport_no TEXT;
ALTER TABLE agents ADD COLUMN agent_type TEXT;
ALTER TABLE agents ADD COLUMN purpose TEXT;
ALTER TABLE agents ADD COLUMN lifetime TEXT;
ALTER TABLE agents ADD COLUMN owner TEXT NOT NULL DEFAULT 'ayman';
CREATE UNIQUE INDEX idx_agents_passport_no ON agents(passport_no) WHERE passport_no IS NOT NULL;
