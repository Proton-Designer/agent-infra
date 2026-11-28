-- CHAT-KEYS: one cloud connector (the "door"), several identities. The owner mints a key; a chat passes it as `agent_key` on its
-- tool calls and acts as that child agent. Only its SHA-256 is kept. These keys are NOT bearer tokens: they live in their own table
-- and are worth nothing without the door's own token.
CREATE TABLE chat_keys (
  agent_id     TEXT PRIMARY KEY REFERENCES agents(id),
  door_id      TEXT NOT NULL REFERENCES agents(id),
  key_hash     TEXT NOT NULL UNIQUE,
  created_by   TEXT NOT NULL,
  created_at   TEXT NOT NULL,
  last_used_at TEXT,
  revoked_at   TEXT
);
CREATE INDEX chat_keys_door ON chat_keys(door_id);
-- a message sent under a key keeps the door's connector mark (031): it must not read as an agent that came in by itself
CREATE TRIGGER messages_via_chat_key AFTER INSERT ON messages
WHEN EXISTS (SELECT 1 FROM chat_keys k JOIN oauth_grants g ON g.agent_id = k.door_id WHERE k.agent_id = NEW.sender_id)
BEGIN
  UPDATE messages SET
    via_client = (SELECT MIN(g.client_id) FROM chat_keys k JOIN oauth_grants g ON g.agent_id = k.door_id
                  WHERE k.agent_id = NEW.sender_id),
    via_slots = (SELECT group_concat(g.slot, ',') FROM chat_keys k JOIN oauth_grants g ON g.agent_id = k.door_id
                 WHERE k.agent_id = NEW.sender_id)
    WHERE seq = NEW.seq;
END;
