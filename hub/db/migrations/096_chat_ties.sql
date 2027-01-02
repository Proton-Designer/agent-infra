-- Item 32 D: a chat on a shared connector is recognised by the session field its app sends (hub/agents/chat_ties.py).
-- Only a SHA-256 of (connector id + value) is kept, never the value.
CREATE TABLE chat_ties (
  hash       TEXT PRIMARY KEY,
  door_id    TEXT NOT NULL REFERENCES agents(id),
  kind       TEXT NOT NULL,
  agent_id   TEXT REFERENCES agents(id),  -- the chat name it was seen with; NULL = none yet
  first_seen TEXT NOT NULL,
  last_seen  TEXT NOT NULL,
  calls      INTEGER NOT NULL,
  mixed      INTEGER NOT NULL DEFAULT 0 CHECK (mixed IN (0, 1))  -- seen with two names: recognises nobody, for good
);
CREATE INDEX chat_ties_door ON chat_ties(door_id);

-- the id of the conversation that asked for a name: after the yes it carries that name
ALTER TABLE persona_requests ADD COLUMN tie TEXT;
