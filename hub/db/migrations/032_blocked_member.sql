-- TASK-214: a team member sitting in one long foreground command while messages arrive (NULL = it is not), as the host supervisor sees
-- it: since when, and how many messages are waiting.
ALTER TABLE team_member_state ADD COLUMN blocked_since TEXT;
ALTER TABLE team_member_state ADD COLUMN blocked_waiting INTEGER;
