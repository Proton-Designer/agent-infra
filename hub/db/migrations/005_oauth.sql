-- OAuth 2.1 authorization server for the public endpoint (TASK-023). Hashes only: codes, secrets and
-- refresh tokens are SHA-256 at rest, like agent tokens. Access tokens are ordinary `tokens` rows with
-- an `audience` (migration 003).
CREATE TABLE oauth_clients (            -- cache of fetched Client ID Metadata Documents
  client_id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  redirect_uris TEXT NOT NULL,          -- JSON array
  fetched_at TEXT NOT NULL,
  expires_at TEXT NOT NULL
);

CREATE TABLE oauth_requests (           -- one authorization request, from /authorize to code redemption
  id TEXT PRIMARY KEY,
  secret_hash TEXT NOT NULL,            -- held by the waiting browser page only
  client_id TEXT NOT NULL,
  client_name TEXT NOT NULL,
  redirect_uri TEXT NOT NULL,
  state TEXT,
  scope_requested TEXT NOT NULL,
  resource TEXT NOT NULL,
  code_challenge TEXT NOT NULL,
  ip TEXT,                              -- requester address (per-IP pending cap)
  doc_hash TEXT NOT NULL DEFAULT '',    -- hash of the client document this request was made against
  changed INTEGER NOT NULL DEFAULT 0,   -- 1 = the document differs from the one the owner approved before
  status TEXT NOT NULL CHECK (status IN ('pending','approved','denied','issued','redeemed','expired')),
  scopes_granted TEXT,                  -- JSON array, set by the owner at approval
  agent_id TEXT REFERENCES agents(id),
  code_hash TEXT UNIQUE,
  code_expires_at TEXT,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  decided_at TEXT
);
CREATE INDEX idx_oauth_requests_status ON oauth_requests(status);

CREATE TABLE oauth_grants (             -- one connector (client_id) = one public-tier agent (ADR 0009)
  client_id TEXT PRIMARY KEY,
  agent_id TEXT NOT NULL REFERENCES agents(id),
  client_name TEXT NOT NULL,
  redirect_uris TEXT NOT NULL DEFAULT '[]',   -- what the owner approved (JSON)
  doc_hash TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);

CREATE TABLE oauth_refresh (
  id TEXT PRIMARY KEY,
  hash TEXT NOT NULL UNIQUE,
  family TEXT NOT NULL,                 -- the authorization request that started the chain
  agent_id TEXT NOT NULL REFERENCES agents(id),
  client_id TEXT NOT NULL,
  resource TEXT NOT NULL,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  used_at TEXT,
  revoked_at TEXT
);
CREATE INDEX idx_oauth_refresh_family ON oauth_refresh(family);
