-- 002: tiny key/value table for hub-wide state (global pause survives restarts)
CREATE TABLE hub_state (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  updated_by TEXT
);
INSERT INTO hub_state(key, value, updated_at) VALUES ('paused', '0', strftime('%Y-%m-%dT%H:%M:%fZ','now'));
