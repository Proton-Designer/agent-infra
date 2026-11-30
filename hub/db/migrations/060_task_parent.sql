-- PIPELINE-DERIVE step 6: a job of several steps is a parent card with one child card per step. One level only.
ALTER TABLE tasks ADD COLUMN parent_id TEXT REFERENCES tasks(message_id) ON DELETE SET NULL;
CREATE INDEX tasks_parent ON tasks(parent_id) WHERE parent_id IS NOT NULL;
