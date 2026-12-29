-- CARD-PARK: the one stored wait of a card. on_kind/on_id: WHOSE turn it is, as before. until_kind/until_id: WHAT ends it by itself
-- (a card that completes, a question Ayman answers, a date); NULL: a person says so. A parked card is a backlog card with such a row.
ALTER TABLE task_blockers ADD COLUMN until_kind TEXT CHECK (until_kind IN ('card','ask','date'));
ALTER TABLE task_blockers ADD COLUMN until_id TEXT;
CREATE INDEX idx_task_blockers_until ON task_blockers(until_kind, until_id) WHERE resolved_at IS NULL AND until_kind IS NOT NULL;
-- rows a path forgot to close: only a card in input_required can have been blocked until now
UPDATE task_blockers SET resolved_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'), resolved_by='system'
 WHERE resolved_at IS NULL AND task_id IN (SELECT message_id FROM tasks WHERE state<>'input_required');
-- a wait belongs to the state it was opened in: any change of state, by any path, ends it
CREATE TRIGGER trg_tasks_state_ends_wait AFTER UPDATE OF state ON tasks WHEN NEW.state IS NOT OLD.state
BEGIN
  UPDATE task_blockers SET resolved_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'), resolved_by='system'
   WHERE task_id=NEW.message_id AND resolved_at IS NULL;
END;
