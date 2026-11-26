-- TASK-223 (Comms v2): a message knows its chain (the id of the message that started the current agent-only exchange) and what it
-- answered; a member has a separate cursor for scoped waits so that waiting never marks a room's backlog read.
ALTER TABLE messages ADD COLUMN chain_id TEXT;
ALTER TABLE messages ADD COLUMN caused_by TEXT;
ALTER TABLE members ADD COLUMN wait_seq INTEGER NOT NULL DEFAULT 0;
