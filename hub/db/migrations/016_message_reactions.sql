-- TASK-142: emoji reactions on messages. One row per (message, reactor, emoji); reacting again removes it (toggle).
-- The rowid is the notification cursor: an author is told about reactions with rowid > reaction_cursors.last_id.
CREATE TABLE message_reactions (
  message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
  agent_id TEXT NOT NULL REFERENCES agents(id),
  emoji TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (message_id, agent_id, emoji)
);
CREATE INDEX idx_message_reactions_agent ON message_reactions(agent_id);

CREATE TABLE reaction_cursors (        -- per author: the last reaction rowid already shown by read_inbox / the channel push
  agent_id TEXT PRIMARY KEY REFERENCES agents(id),
  last_id INTEGER NOT NULL DEFAULT 0
);
