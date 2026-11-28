-- TEAM-MEMBERS-UI: on an ADOPTED team (the host only observes it), a member added from the console is the host's to run: it creates its
-- identity and files, starts it in its own window of the team's tmux session, and stops and revokes it on removal. 0 = observed.
ALTER TABLE team_members ADD COLUMN managed INTEGER NOT NULL DEFAULT 0;
