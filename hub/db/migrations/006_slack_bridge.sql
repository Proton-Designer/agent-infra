-- Slack bridge for Spectre (TASK-035): what we posted to Slack (slack ts <-> hub message, so a Slack thread
-- reply maps back to the room it answers), what we have already looked at (dedupe by Slack ts across
-- restarts), and small key/value state (watermarks).
CREATE TABLE slack_out (
  hub_message_id TEXT PRIMARY KEY,
  room_id TEXT NOT NULL,
  agent_id TEXT NOT NULL,           -- the bridged identity (e.g. spectre)
  seq INTEGER NOT NULL,             -- the hub message's seq: send order
  state TEXT NOT NULL DEFAULT 'pending',  -- pending | sent | dropped
  slack_ts TEXT,                    -- the Slack message ts once sent
  queued_at TEXT NOT NULL,
  sent_at TEXT,
  last_reply_ts TEXT,               -- newest thread reply of ours already looked at
  failures INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX idx_slack_out_ts ON slack_out(slack_ts) WHERE slack_ts IS NOT NULL;
CREATE INDEX idx_slack_out_state ON slack_out(state, seq);
CREATE TABLE slack_seen (
  ts TEXT PRIMARY KEY,              -- Slack message ts (unique per channel)
  at TEXT NOT NULL,
  outcome TEXT NOT NULL             -- posted | dropped:<reason>
);
CREATE TABLE slack_state (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
-- inbound dedupe asks "did we already post this Slack ts?" for every message: indexed, not a scan
CREATE INDEX idx_messages_bridge_slack ON messages(json_extract(data, '$.bridge.slack_ts'));
