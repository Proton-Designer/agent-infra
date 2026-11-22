-- 001_init: docs/20-messaging-hub.md section 3
CREATE TABLE agents (
  id TEXT PRIMARY KEY,
  display_name TEXT,
  kind TEXT NOT NULL CHECK (kind IN ('claude_code','subagent','claude_app','claude_routine','spectre','chatgpt','gemini','perplexity','sdk_worker','voice','human','system')),
  lifecycle TEXT NOT NULL CHECK (lifecycle IN ('permanent','session','ephemeral')),
  parent_id TEXT REFERENCES agents(id),
  machine TEXT,
  trust_tier TEXT NOT NULL CHECK (trust_tier IN ('owner','local','public','external')),
  scopes TEXT NOT NULL DEFAULT '[]',
  agent_card TEXT,
  wake TEXT,
  contact_policy TEXT NOT NULL DEFAULT 'open' CHECK (contact_policy IN ('open','contacts_only','block_all')),
  created_at TEXT NOT NULL,
  expires_at TEXT,
  revoked_at TEXT
);
CREATE INDEX idx_agents_parent ON agents(parent_id);
CREATE INDEX idx_agents_expires ON agents(expires_at);

CREATE TABLE tokens (
  id TEXT PRIMARY KEY,
  agent_id TEXT NOT NULL REFERENCES agents(id),
  hash TEXT NOT NULL UNIQUE,  -- SHA-256 hex only; plaintext never stored
  created_at TEXT NOT NULL,
  last_used_at TEXT,
  expires_at TEXT,
  revoked_at TEXT
);
CREATE INDEX idx_tokens_agent ON tokens(agent_id);

CREATE TABLE presence (
  agent_id TEXT PRIMARY KEY REFERENCES agents(id),
  status TEXT NOT NULL DEFAULT 'offline' CHECK (status IN ('idle','busy','blocked','away','offline')),
  task TEXT,
  eta TEXT,
  heartbeat_at TEXT,
  connected INTEGER NOT NULL DEFAULT 0,
  connection_kind TEXT
);

CREATE TABLE rooms (
  id TEXT PRIMARY KEY,
  name TEXT UNIQUE,
  kind TEXT NOT NULL CHECK (kind IN ('dm','group','channel')),
  topic TEXT,
  created_by TEXT REFERENCES agents(id),
  created_at TEXT NOT NULL,
  archived_at TEXT,
  post_policy TEXT NOT NULL DEFAULT 'all' CHECK (post_policy IN ('all','admins')),
  invite_policy TEXT NOT NULL DEFAULT 'members' CHECK (invite_policy IN ('members','admins')),
  retention_days INTEGER NOT NULL DEFAULT 90
);

CREATE TABLE members (
  room_id TEXT NOT NULL REFERENCES rooms(id),
  agent_id TEXT NOT NULL REFERENCES agents(id),
  role TEXT NOT NULL DEFAULT 'member' CHECK (role IN ('owner','admin','member')),
  joined_at TEXT NOT NULL,
  last_read_seq INTEGER NOT NULL DEFAULT 0,
  notify TEXT NOT NULL DEFAULT 'mentions' CHECK (notify IN ('all','mentions','none')),
  PRIMARY KEY (room_id, agent_id)
);
CREATE INDEX idx_members_agent ON members(agent_id);

CREATE TABLE messages (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  id TEXT NOT NULL UNIQUE,
  room_id TEXT NOT NULL REFERENCES rooms(id),
  sender_id TEXT NOT NULL REFERENCES agents(id),
  kind TEXT NOT NULL DEFAULT 'text' CHECK (kind IN ('text','task','task_update','status','system','handoff')),
  body TEXT NOT NULL CHECK (length(CAST(body AS BLOB)) <= 16384),
  data TEXT CHECK (data IS NULL OR length(CAST(data AS BLOB)) <= 65536),
  thread_root TEXT,
  mentions TEXT,
  requires_ack INTEGER NOT NULL DEFAULT 0,
  hop INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  expires_at TEXT
);
CREATE INDEX idx_messages_room_seq ON messages(room_id, seq);
CREATE INDEX idx_messages_thread ON messages(thread_root);
CREATE INDEX idx_messages_expires ON messages(expires_at);

CREATE TABLE acks (
  message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
  agent_id TEXT NOT NULL REFERENCES agents(id),
  at TEXT NOT NULL,
  PRIMARY KEY (message_id, agent_id)
);

CREATE TABLE tasks (
  message_id TEXT PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
  state TEXT NOT NULL DEFAULT 'submitted' CHECK (state IN ('submitted','working','input_required','completed','failed','canceled')),
  assignee_id TEXT REFERENCES agents(id),
  claimed_at TEXT,
  updated_at TEXT NOT NULL,
  result_ref TEXT
);
CREATE INDEX idx_tasks_state ON tasks(state);

CREATE TABLE wake_log (
  id TEXT PRIMARY KEY,
  agent_id TEXT NOT NULL,
  type TEXT NOT NULL,
  reason TEXT,
  at TEXT NOT NULL,
  ok INTEGER NOT NULL DEFAULT 1,
  error TEXT
);
CREATE INDEX idx_wake_agent_at ON wake_log(agent_id, at);

CREATE TABLE audit_log (
  id TEXT PRIMARY KEY,
  at TEXT NOT NULL,
  agent_id TEXT,
  action TEXT NOT NULL,
  target TEXT,
  detail TEXT
);
CREATE INDEX idx_audit_at ON audit_log(at);
-- append-only
CREATE TRIGGER audit_log_no_update BEFORE UPDATE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
CREATE TRIGGER audit_log_no_delete BEFORE DELETE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;

-- full-text search over message bodies (external content: no second copy of bodies beyond the index)
CREATE VIRTUAL TABLE messages_fts USING fts5(body, content='messages', content_rowid='seq');
CREATE TRIGGER messages_ai AFTER INSERT ON messages BEGIN
  INSERT INTO messages_fts(rowid, body) VALUES (new.seq, new.body);
END;
CREATE TRIGGER messages_ad AFTER DELETE ON messages BEGIN
  INSERT INTO messages_fts(messages_fts, rowid, body) VALUES ('delete', old.seq, old.body);
END;
CREATE TRIGGER messages_au AFTER UPDATE OF body ON messages BEGIN
  INSERT INTO messages_fts(messages_fts, rowid, body) VALUES ('delete', old.seq, old.body);
  INSERT INTO messages_fts(rowid, body) VALUES (new.seq, new.body);
END;
