-- PAIR-LIMIT-PROGRESS: the loop breaker reads one chain's messages and a card's earlier moves inside the send's write.
CREATE INDEX IF NOT EXISTS idx_messages_chain ON messages(chain_id) WHERE chain_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_audit_target ON audit_log(target, action);
-- ...and the break a stopped chain is on (no loop limit waits for a person): it survives a restart.
CREATE TABLE loop_breaks (
  key TEXT PRIMARY KEY,          -- room|a|b for two agents, else the chain
  room_id TEXT NOT NULL,
  chain_id TEXT,
  agents TEXT NOT NULL,          -- "a,b", sorted
  kind TEXT NOT NULL,            -- pair | hop | tasks
  step INTEGER NOT NULL,         -- breaks in a row; 0 = progress cleared them
  base TEXT NOT NULL,            -- messages newer than this count
  until TEXT NOT NULL DEFAULT '',
  stopped_at TEXT NOT NULL DEFAULT '',
  refused TEXT NOT NULL DEFAULT '',  -- who was refused in this break, to be rung once when it ends
  rung INTEGER NOT NULL DEFAULT 0
);
-- What the hub writes for a card (review asked, verdict given, card handed over) is sent as the agent who acted, but is no part
-- of their exchange: never held by a break and never counted. Set by hub code only; nothing a sender writes can set it.
ALTER TABLE messages ADD COLUMN card_event INTEGER NOT NULL DEFAULT 0;
