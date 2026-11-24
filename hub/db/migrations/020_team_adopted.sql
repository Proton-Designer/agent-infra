-- TASK-173: an ADOPTED team already runs (its tmux windows exist, some members have hub identities): the hub records it and the host only
-- observes it (reports state), never launches, restarts, kills or types into its windows. tmux_session = the existing session; the
-- members' tmux_target (team_members, from 017) = "<session>:<window>".
ALTER TABLE teams ADD COLUMN mode TEXT NOT NULL DEFAULT 'managed' CHECK (mode IN ('managed','adopted'));
ALTER TABLE teams ADD COLUMN tmux_session TEXT;
