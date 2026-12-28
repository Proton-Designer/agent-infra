-- SEND-ONLY-FORWARD: who reads for an address that only sends (inbox_to), or that nobody reads it at all (send_only).
ALTER TABLE agents ADD COLUMN inbox_to TEXT;
ALTER TABLE agents ADD COLUMN send_only INTEGER NOT NULL DEFAULT 0;
UPDATE agents SET inbox_to='jarvis-orch' WHERE id='jarvis-mini' AND EXISTS(SELECT 1 FROM agents WHERE id='jarvis-orch');
UPDATE agents SET display_name='Jarvis (voice, send-only)' WHERE id='jarvis-mini';
