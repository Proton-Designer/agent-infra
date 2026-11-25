-- 022 (TASK-186): system rooms: signal, not noise. Idempotent; nothing is deleted except dead membership rows; no message is touched.
-- 1. Dead identities (revoked, or a session that expired) are removed from every non-DM room. Their DMs keep the row: the console reads
--    "a member is revoked or expired" from it to file the conversation away. (scripts/prod.sh backs the db up before a migration.)
DELETE FROM members
 WHERE room_id IN (SELECT id FROM rooms WHERE kind <> 'dm')
   AND agent_id IN (SELECT id FROM agents
                     WHERE revoked_at IS NOT NULL
                        OR (expires_at IS NOT NULL AND expires_at <= strftime('%Y-%m-%dT%H:%M:%fZ', 'now')));
-- 2. #announcements and #work-queue are archived: the hub refuses new posts, the history stays readable, and it is reversible with
--    UPDATE rooms SET archived_at=NULL. Nothing posts there any more (the self-test uses #selftest; tasks go to an agent or a team room).
UPDATE rooms SET archived_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
 WHERE id IN ('room-announcements', 'room-work-queue') AND archived_at IS NULL;
-- 3. #selftest: the hidden room of the daily task round trip. Created by `system` like the other feeds, filed away in the console's
--    Archive section by default (console_state), and NOT auto-joined by new agents (the join queries skip it).
INSERT OR IGNORE INTO rooms(id, name, kind, topic, created_by, created_at, post_policy, invite_policy, console_state, console_state_at)
SELECT 'room-selftest', '#selftest', 'channel', 'The daily self-test task round trip (hidden)', 'system',
       strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), 'all', 'admins', 'archived', strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
 WHERE EXISTS (SELECT 1 FROM agents WHERE id = 'system');  -- a fresh database has no `system` yet: hub.db.migrate.seed() creates the room then
INSERT OR IGNORE INTO members(room_id, agent_id, role, joined_at, notify)
SELECT 'room-selftest', id, CASE WHEN id = 'system' THEN 'owner' ELSE 'member' END, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), 'none'
  FROM agents WHERE id IN ('system', 'selftest') AND revoked_at IS NULL;
