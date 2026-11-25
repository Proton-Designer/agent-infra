-- TASK-194: the context-window use an agent reports about ITSELF (hub_channel reads its own session transcript). One row per agent, the
-- newest report. NULL ctx_pct = "unknown" (the model's window is not known / no usage in the transcript yet), with the short `reason`.
-- Numbers only: no transcript text, no message content.
CREATE TABLE agent_context (
  agent_id TEXT PRIMARY KEY,
  ctx_pct REAL CHECK (ctx_pct IS NULL OR (ctx_pct >= 0 AND ctx_pct <= 100)),
  tokens INTEGER,
  window INTEGER,
  model TEXT,
  reason TEXT,
  reported_at TEXT NOT NULL
);
