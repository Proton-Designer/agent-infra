-- Item 32: an unnamed chat on a shared connector asks for a name of its own; the owner answers with one tap
-- (hub/agents/personas_requests.py). A request grants nothing: the name exists only after his yes.
CREATE TABLE persona_requests (
  id         TEXT PRIMARY KEY,
  name       TEXT NOT NULL,
  door_id    TEXT NOT NULL REFERENCES agents(id),
  purpose    TEXT NOT NULL,  -- written by the chat: shown as that, never trusted
  state      TEXT NOT NULL CHECK (state IN ('waiting', 'yes', 'keep', 'no', 'lapsed')),
  created_at TEXT NOT NULL,
  decided_at TEXT,
  decided_by TEXT
);
CREATE UNIQUE INDEX persona_requests_waiting ON persona_requests(door_id, name) WHERE state = 'waiting';
CREATE INDEX persona_requests_door ON persona_requests(door_id, name, created_at);
