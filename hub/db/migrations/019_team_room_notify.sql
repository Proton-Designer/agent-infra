-- TASK-172: members of a team room hear every message there (notify='all'), not only @mentions. Idempotent: raises 'mentions' rows of
-- ACTIVE team members to 'all' in their team's room; a member who chose 'none' keeps it. New members get 'all' at room sync
-- (hub/teams/service.py sync_room). Backup before applying on prod: sqlite3 .backup.
UPDATE members SET notify = 'all'
 WHERE notify = 'mentions'
   AND EXISTS (SELECT 1 FROM teams t JOIN team_members tm ON tm.team_id = t.id
                WHERE t.room_id = members.room_id AND tm.agent_id = members.agent_id AND tm.removed_at IS NULL);
