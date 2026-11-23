-- 013: the console's own per-room organisation (TASK-130): 'archived' (the owner filed it away) or 'visible' (the owner pulled it
-- back out of the automatic Archive). NULL = the automatic rules decide. This is NOT rooms.archived_at (that one makes the hub refuse
-- new messages); a console-archived room keeps working and stays searchable.
ALTER TABLE rooms ADD COLUMN console_state TEXT CHECK (console_state IN ('archived', 'visible'));
ALTER TABLE rooms ADD COLUMN console_state_at TEXT;
