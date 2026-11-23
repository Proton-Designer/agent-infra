-- RFC 7591 dynamic client registration (TASK-096): a registered client lives in oauth_clients next to
-- the cached Client ID Metadata Documents. client_id is an opaque `dcr-...` id, never a URL.
ALTER TABLE oauth_clients ADD COLUMN registered INTEGER NOT NULL DEFAULT 0;
ALTER TABLE oauth_clients ADD COLUMN auth_method TEXT NOT NULL DEFAULT 'none';
ALTER TABLE oauth_clients ADD COLUMN secret_hash TEXT;      -- SHA-256 of the client_secret (confidential only)
ALTER TABLE oauth_clients ADD COLUMN ip TEXT;               -- registering address (per-IP cap)
