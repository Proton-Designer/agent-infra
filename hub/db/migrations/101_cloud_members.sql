-- CLOUD-MEMBERS: Ayman himself made this cloud chat a member. Without it a member of that name gets nothing of a cloud member's. Only adds.
ALTER TABLE team_members ADD COLUMN cloud_ok INTEGER NOT NULL DEFAULT 0 CHECK (cloud_ok IN (0,1));
