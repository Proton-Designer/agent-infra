-- RFC 8707 audience binding (MCP authorization spec 2026-07-28): an OAuth-issued access token names
-- the resource it is for. NULL = a static per-agent token (valid on the private endpoint and, for
-- public/external tiers only, on the public one). A token with an audience is valid ONLY on the
-- resource it names.
ALTER TABLE tokens ADD COLUMN audience TEXT;
