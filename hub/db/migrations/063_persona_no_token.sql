-- PERSONA-TOKEN: a persona speaks only through its connector's token and never holds one of its own. Any live token of a persona
-- (made by an owner "rotate token" before the rule existed) is revoked, and each one is audited.
INSERT INTO audit_log(id, at, agent_id, action, target, detail)
SELECT 'mig063-' || t.id, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), 'system', 'token.revoke', t.agent_id, '{"reason":"persona_no_token"}'
FROM tokens t JOIN personas p ON p.agent_id = t.agent_id WHERE t.revoked_at IS NULL;
UPDATE tokens SET revoked_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
WHERE revoked_at IS NULL AND agent_id IN (SELECT agent_id FROM personas);
