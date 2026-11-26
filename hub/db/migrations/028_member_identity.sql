-- TASK-204: whether a running team member is actually on the hub AS its team agent, as the host supervisor sees it ('ok' | 'lost';
-- NULL = not running or not judged), since when, and when the "restarted with its identity" line was last posted.
ALTER TABLE team_member_state ADD COLUMN identity TEXT CHECK (identity IS NULL OR identity IN ('ok','lost'));
ALTER TABLE team_member_state ADD COLUMN identity_since TEXT;
ALTER TABLE team_member_state ADD COLUMN identity_noted_at TEXT;
