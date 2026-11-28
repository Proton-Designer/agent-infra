-- CHAT-PERSONAS: the secret per-chat key is replaced by an owner-registered persona NAME (Claude will not pass keys). One cloud
-- connector (the "door"), several identities: a tool call names a persona and acts as that child agent of THIS door. The name is
-- not a secret and authorises nothing by itself.
CREATE TABLE personas (
  agent_id     TEXT PRIMARY KEY REFERENCES agents(id),
  door_id      TEXT NOT NULL REFERENCES agents(id),
  created_by   TEXT NOT NULL,
  created_at   TEXT NOT NULL,
  last_used_at TEXT,
  revoked_at   TEXT
);
CREATE INDEX personas_door ON personas(door_id);
-- the keyed identities of before stay as revoked history: none of them can be named
INSERT INTO personas(agent_id, door_id, created_by, created_at, last_used_at, revoked_at)
  SELECT agent_id, door_id, created_by, created_at, last_used_at,
         COALESCE(revoked_at, strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) FROM chat_keys;
DROP TRIGGER messages_via_chat_key;
DROP TABLE chat_keys;
-- a persona's message keeps the door's connector mark (031): it must not read as an agent that came in by itself
CREATE TRIGGER messages_via_persona AFTER INSERT ON messages
WHEN EXISTS (SELECT 1 FROM personas p JOIN oauth_grants g ON g.agent_id = p.door_id WHERE p.agent_id = NEW.sender_id)
BEGIN
  UPDATE messages SET
    via_client = (SELECT MIN(g.client_id) FROM personas p JOIN oauth_grants g ON g.agent_id = p.door_id
                  WHERE p.agent_id = NEW.sender_id),
    via_slots = (SELECT group_concat(g.slot, ',') FROM personas p JOIN oauth_grants g ON g.agent_id = p.door_id
                 WHERE p.agent_id = NEW.sender_id)
    WHERE seq = NEW.seq;
END;
