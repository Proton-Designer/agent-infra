-- TASK-222: which connector a cloud identity spoke through is fixed when the message is sent, not read from today's binding (a later
-- split of a shared identity must not relabel history). The raw grant facts are stored; the label is built in one place (envelope).
ALTER TABLE messages ADD COLUMN via_client TEXT;
ALTER TABLE messages ADD COLUMN via_slots TEXT;
-- messages from before this migration: the binding as it is now, which is before any split can have run
UPDATE messages SET
  via_client = (SELECT MIN(g.client_id) FROM oauth_grants g WHERE g.agent_id = messages.sender_id),
  via_slots = (SELECT group_concat(g.slot, ',') FROM oauth_grants g WHERE g.agent_id = messages.sender_id)
  WHERE sender_id IN (SELECT agent_id FROM oauth_grants);
CREATE TRIGGER messages_via AFTER INSERT ON messages
WHEN EXISTS (SELECT 1 FROM oauth_grants g WHERE g.agent_id = NEW.sender_id)
BEGIN
  UPDATE messages SET
    via_client = (SELECT MIN(g.client_id) FROM oauth_grants g WHERE g.agent_id = NEW.sender_id),
    via_slots = (SELECT group_concat(g.slot, ',') FROM oauth_grants g WHERE g.agent_id = NEW.sender_id)
    WHERE seq = NEW.seq;
END;
