-- 023 (TASK-187): who filed a room away. 'auto' = the retention job did (a new message reopens it); 'owner' = the owner did (it stays put).
-- NULL on an old row means "the owner" (every console_state written before this was an owner action). The retention settings live in
-- hub_state under chat.* keys (see hub/console/retention.py); a missing key means its default.
ALTER TABLE rooms ADD COLUMN console_state_by TEXT CHECK (console_state_by IN ('auto', 'owner'));
