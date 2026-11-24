-- TASK-139: one hub identity per cloud agent. The owner creates a slot (slug); the connector URL
-- /a/<slug>/mcp (and /a/<slug>/brain/mcp) is that agent's address. An OAuth grant is keyed by
-- (client_id, slot): claude.ai uses ONE client_id for every connector, so the client alone cannot say
-- WHICH cloud agent is speaking. slot '' = the classic /mcp and /brain/mcp resources.
CREATE TABLE cloud_slots (
  slug TEXT PRIMARY KEY CHECK (slug GLOB '[a-z]*' AND length(slug) BETWEEN 2 AND 31),
  display_name TEXT NOT NULL,
  kind TEXT NOT NULL,
  agent_id TEXT REFERENCES agents(id),   -- NULL until the first approved sign-in on the slot
  created_at TEXT NOT NULL,
  bound_at TEXT
);

CREATE TABLE oauth_grants_new (
  client_id TEXT NOT NULL,
  slot TEXT NOT NULL DEFAULT '',
  agent_id TEXT NOT NULL REFERENCES agents(id),
  client_name TEXT NOT NULL,
  redirect_uris TEXT NOT NULL DEFAULT '[]',
  doc_hash TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  PRIMARY KEY (client_id, slot)
);
INSERT INTO oauth_grants_new(client_id, slot, agent_id, client_name, redirect_uris, doc_hash, created_at)
  SELECT client_id, '', agent_id, client_name, redirect_uris, doc_hash, created_at FROM oauth_grants;
DROP TABLE oauth_grants;
ALTER TABLE oauth_grants_new RENAME TO oauth_grants;
CREATE INDEX idx_oauth_grants_agent ON oauth_grants(agent_id);

-- Duet keeps its agent (id, alias, wake config, Deen membership): the slot `duet` is pre-bound to it.
INSERT INTO cloud_slots(slug, display_name, kind, agent_id, created_at, bound_at)
  SELECT 'duet', 'Duet', 'claude_app', id, strftime('%Y-%m-%dT%H:%M:%fZ','now'), strftime('%Y-%m-%dT%H:%M:%fZ','now')
  FROM agents WHERE id = 'oauth-claude-ai-cb7f' AND revoked_at IS NULL;
