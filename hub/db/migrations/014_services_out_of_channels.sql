-- Background services (hub/agents/services.py) leave the shared system channels they never post in.
-- `system` keeps every channel; `selftest` keeps #ops and #work-queue. Messages are untouched.
DELETE FROM members
WHERE room_id IN (SELECT id FROM rooms WHERE created_by = 'system' AND kind = 'channel')
  AND (
    agent_id IN ('brain-svc', 'brain-indexer', 'console-brain', 'redteam')
    OR agent_id LIKE 'node-%' OR agent_id LIKE 'launcher-%' OR agent_id LIKE 'hub-node%'
    OR (agent_id = 'selftest' AND room_id NOT IN ('room-ops', 'room-work-queue'))
  );
