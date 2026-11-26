-- TASK-210 (part A): directives reach their agents. `version` counts material changes; `authors` records who last wrote each quoted
-- field ({title, definition_of_done, details, due_at} -> agent id; NULL = from before this feature, never delivered by itself).
-- goal_deliveries is the outbox and the record: one row per (directive, version, recipient), written in the same transaction as the
-- change, so a crash, a hub pause or a failed send never loses a notification and a retry never repeats one. `body` and `sender` are
-- fixed when the row is written: a later edit by someone else can never travel under the earlier author's name.
ALTER TABLE goals ADD COLUMN version INTEGER NOT NULL DEFAULT 1;
ALTER TABLE goals ADD COLUMN authors TEXT;

CREATE TABLE goal_deliveries (
  goal_id TEXT NOT NULL REFERENCES goals(id) ON DELETE CASCADE,
  version INTEGER NOT NULL,
  agent_id TEXT NOT NULL,
  team_id TEXT,                          -- the team the recipient holds it for (NULL = assigned by name)
  role TEXT NOT NULL CHECK (role IN ('holder','fyi')),
  event TEXT NOT NULL CHECK (event IN ('new','changed','stop','unassigned')),
  sender TEXT NOT NULL,                  -- 'ayman' (owner_verified) or 'system' (untrusted data)
  body TEXT NOT NULL,
  pull_only INTEGER NOT NULL DEFAULT 0,  -- a chat connector: gets the message, no ack expected, no escalation
  superseded INTEGER NOT NULL DEFAULT 0,
  message_id TEXT,
  sent_at TEXT,
  received_at TEXT,                     -- the recipient opened it (get_directive): proof it arrived
  acked_at TEXT,
  plan TEXT,
  acceptance TEXT,
  wait_s INTEGER NOT NULL DEFAULT 0,     -- seconds the recipient was connected without acknowledging
  offline_s INTEGER NOT NULL DEFAULT 0,  -- seconds it was not connected without acknowledging
  ticked_at TEXT,
  reminded_at TEXT,
  escalated_at TEXT,
  pinged_at TEXT,                        -- the #ops line for an escalation (held during quiet hours)
  created_at TEXT NOT NULL,
  PRIMARY KEY (goal_id, version, agent_id)
);
CREATE INDEX goal_deliveries_agent ON goal_deliveries(agent_id, goal_id, version);
