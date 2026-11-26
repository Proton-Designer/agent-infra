-- TASK-242: role addressing. Who holds a role (granted by Ayman only; no seed, no holders to start with) and every message that
-- was addressed to `<role>@`: who took it and why, or that it waits for a holder. `request` keeps what was asked to be sent until
-- it is sent (then NULL); the sender columns are the authenticated sender's, written by the send path only.
CREATE TABLE roles (           -- every role Ayman has ever given: a send to any other name is refused, never queued
  name TEXT PRIMARY KEY,
  created_at TEXT NOT NULL
);
CREATE TABLE role_holders (
  role TEXT NOT NULL,
  agent_id TEXT NOT NULL REFERENCES agents(id),
  added_by TEXT NOT NULL,
  added_at TEXT NOT NULL,
  last_assigned_at TEXT,
  PRIMARY KEY (role, agent_id)
);
CREATE TABLE role_messages (
  id TEXT PRIMARY KEY,
  role TEXT NOT NULL,
  sender_id TEXT NOT NULL,
  sender TEXT NOT NULL,            -- JSON of the sender's authenticated context at the time of the send
  request TEXT,                    -- JSON {body, data, kind, task, requires_ack, mentions, mention_chosen}; NULL once sent
  client_msg_id TEXT,
  state TEXT NOT NULL CHECK (state IN ('queued','sent','dead')),
  created_at TEXT NOT NULL,
  decided_at TEXT,
  agent_id TEXT,                   -- who took it
  reason TEXT,                     -- why that one (or why it is dead)
  message_id TEXT,
  tried_at TEXT                    -- the sweep's last attempt: those waiting longest for a turn go first
);
CREATE INDEX role_messages_queued ON role_messages(tried_at, created_at) WHERE state='queued';
CREATE INDEX role_messages_message ON role_messages(message_id);
CREATE UNIQUE INDEX role_messages_client ON role_messages(sender_id, client_msg_id) WHERE client_msg_id IS NOT NULL;
