-- RM-6 step 2: the members a host's supervisor closed to sleep. A row = asleep, which is not offline. Only that supervisor writes it,
-- through PUT /v1/sleepers/{agent}: it is the one that closes the member and opens it again.
CREATE TABLE asleep (
  agent_id TEXT PRIMARY KEY,
  host TEXT NOT NULL,
  since TEXT NOT NULL,
  asked_at TEXT NOT NULL DEFAULT ''  -- when Wake was pressed, '' not
);
