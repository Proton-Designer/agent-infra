-- SAGE-TRUST: which messages carry words from outside, and the few acts only Ayman's own tap allows. Only adds tables; nothing
-- reads or writes them while trust_mode is off.
CREATE TABLE outside_marks (
  message_id TEXT PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
  why TEXT NOT NULL CHECK (why IN ('external_tier','item','declared','reply_to_marked','copied')),
  at TEXT NOT NULL
);

-- one question to Ayman that only he can answer. Bound to act + subject + asker, good for 24 h and for one use
CREATE TABLE owner_taps (
  id TEXT PRIMARY KEY,
  act TEXT NOT NULL,
  subject TEXT NOT NULL,               -- what he is asked about: shown to him only, never in the audit log
  asked_by TEXT NOT NULL,
  asked_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  answered_at TEXT,
  answer TEXT CHECK (answer IN ('yes','no')),
  used_at TEXT
);
-- the same file on a marked message and on another one
CREATE INDEX idx_attachments_sha ON attachments(sha256);
