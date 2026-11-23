-- TASK-104: the Agent OS console is reachable from any device with a link + PIN (the public host, /os).
-- One PIN for the owner (6-8 digits, scrypt hash); every login attempt is recorded for the lockout (10 failures / 10 min per
-- source, 40 / 10 min for everybody). The session after a correct PIN is an ordinary 30-day `ayman` token in the console cookie.
CREATE TABLE os_pin (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  salt TEXT NOT NULL,
  hash TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE os_attempts (
  id TEXT PRIMARY KEY,
  at TEXT NOT NULL,
  ip TEXT NOT NULL,
  ok INTEGER NOT NULL
);
CREATE INDEX idx_os_attempts_at ON os_attempts(at);
