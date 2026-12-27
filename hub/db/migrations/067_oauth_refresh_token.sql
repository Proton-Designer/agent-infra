-- OAUTH-REFRESH-LOST-RESPONSE: the access token issued WITH each refresh token, so a retry can be told from a replay (a
-- response nobody ever used was lost). NULL on rows from before this migration.
ALTER TABLE oauth_refresh ADD COLUMN token_id TEXT;
