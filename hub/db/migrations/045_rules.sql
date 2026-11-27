-- Rules (Ayman 2026-11-27): presets (rulesets), their rules, which preset is active for whom, schedules, and what happened.
-- The catalog rows are written at startup from hub/rules/catalog.py (the code is the truth; this copy is for reading).
CREATE TABLE rule_catalog (
  key TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  description TEXT NOT NULL,
  value_type TEXT NOT NULL CHECK (value_type IN ('bool','int','enum','text')),
  choices TEXT NOT NULL DEFAULT '[]',
  default_value TEXT,
  stricter TEXT,
  enforcement TEXT NOT NULL
);
CREATE TABLE rulesets (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  is_default INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX idx_rulesets_default ON rulesets(is_default) WHERE is_default = 1;
CREATE UNIQUE INDEX idx_rulesets_name ON rulesets(lower(name));
CREATE TABLE rules (
  id TEXT PRIMARY KEY,
  ruleset_id TEXT NOT NULL REFERENCES rulesets(id) ON DELETE CASCADE,
  scope_kind TEXT NOT NULL CHECK (scope_kind IN ('all','platform','team','role','agent')),
  scope_id TEXT NOT NULL DEFAULT '',
  rule_key TEXT NOT NULL,
  value TEXT NOT NULL,                         -- JSON
  locked INTEGER NOT NULL DEFAULT 0,
  conditions TEXT NOT NULL DEFAULT '{}',       -- JSON {repo?, machine?}
  note TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX idx_rules_one ON rules(ruleset_id, scope_kind, scope_id, rule_key, conditions);
-- ruleset_id NULL = "back to Default" chosen by hand while a schedule window is open: it holds until the next boundary.
CREATE TABLE rule_activations (
  id TEXT PRIMARY KEY,
  ruleset_id TEXT REFERENCES rulesets(id) ON DELETE CASCADE,
  target TEXT NOT NULL,                        -- 'all' | 'team:<id>'
  started_at TEXT NOT NULL,
  until TEXT,
  source TEXT NOT NULL CHECK (source IN ('manual','schedule')),
  by_id TEXT NOT NULL,
  schedule_id TEXT,
  ended_at TEXT
);
CREATE UNIQUE INDEX idx_rule_activations_open ON rule_activations(target) WHERE ended_at IS NULL;
CREATE TABLE rule_schedules (
  id TEXT PRIMARY KEY,
  ruleset_id TEXT NOT NULL REFERENCES rulesets(id) ON DELETE CASCADE,
  target TEXT NOT NULL,
  days INTEGER NOT NULL,                       -- bit 0 = Monday .. bit 6 = Sunday (the day a window starts)
  start_hhmm TEXT NOT NULL,
  end_hhmm TEXT NOT NULL,                      -- <= start: ends the next day
  tz TEXT NOT NULL DEFAULT 'America/Chicago',
  enabled INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE rule_audit (
  id TEXT PRIMARY KEY,
  at TEXT NOT NULL,
  actor TEXT NOT NULL,
  action TEXT NOT NULL,
  object_kind TEXT NOT NULL,
  object_id TEXT NOT NULL,
  before TEXT,
  after TEXT
);
CREATE INDEX idx_rule_audit_at ON rule_audit(at);
CREATE TABLE rule_violations (
  id TEXT PRIMARY KEY,
  agent_id TEXT NOT NULL,
  rule_key TEXT NOT NULL,
  detail TEXT NOT NULL,
  source TEXT NOT NULL CHECK (source IN ('hook','hub','git')),
  at TEXT NOT NULL
);
CREATE INDEX idx_rule_violations_at ON rule_violations(at);
CREATE INDEX idx_rule_violations_agent ON rule_violations(agent_id, at);
-- what each agent was last told and last read: one change notice per new hash, and drift in the console
CREATE TABLE rule_agent_state (
  agent_id TEXT PRIMARY KEY,
  hash TEXT NOT NULL,
  loaded_hash TEXT NOT NULL,
  loaded_at TEXT NOT NULL,
  repo TEXT
);

-- Seed: behaviour today does not change.
INSERT INTO rulesets(id, name, description, is_default, created_at, updated_at) VALUES
  ('default', 'Default', 'Always in force.', 1, strftime('%Y-%m-%dT%H:%M:%fZ','now'), strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  ('overnight-build', 'Overnight build', 'Work without asking questions; compact earlier.', 0, strftime('%Y-%m-%dT%H:%M:%fZ','now'), strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  ('at-work', 'At work', 'Interrupt only for urgent things.', 0, strftime('%Y-%m-%dT%H:%M:%fZ','now'), strftime('%Y-%m-%dT%H:%M:%fZ','now'));
INSERT INTO rules(id, ruleset_id, scope_kind, scope_id, rule_key, value, locked, created_at, updated_at)
SELECT column1, column2, column3, column4, column5, column6, column7, strftime('%Y-%m-%dT%H:%M:%fZ','now'), strftime('%Y-%m-%dT%H:%M:%fZ','now')
FROM (VALUES
  ('seed-hygiene', 'default', 'all', '', 'pipeline_hygiene', 'true', 0),
  ('seed-identity', 'default', 'all', '', 'commit_identity', 'true', 1),
  ('seed-subagents', 'default', 'team', 'agent-hub', 'no_subagents', 'true', 1),
  ('seed-compact', 'default', 'platform', 'claude_code', 'compact_at_pct', '55', 0),
  ('seed-night-questions', 'overnight-build', 'all', '', 'no_questions_to_owner', 'true', 0),
  ('seed-night-compact', 'overnight-build', 'platform', 'claude_code', 'compact_at_pct', '50', 0),
  ('seed-night-subagents', 'overnight-build', 'all', '', 'no_subagents', 'true', 0),
  ('seed-work-notify', 'at-work', 'all', '', 'owner_notify', '"urgent_only"', 0)
);
-- Schedules ship DISABLED: Ayman turns them on.
INSERT INTO rule_schedules(id, ruleset_id, target, days, start_hhmm, end_hhmm, tz, enabled, created_at, updated_at) VALUES
  ('seed-night', 'overnight-build', 'all', 127, '23:00', '08:00', 'America/Chicago', 0, strftime('%Y-%m-%dT%H:%M:%fZ','now'), strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  ('seed-work', 'at-work', 'all', 31, '09:00', '17:00', 'America/Chicago', 0, strftime('%Y-%m-%dT%H:%M:%fZ','now'), strftime('%Y-%m-%dT%H:%M:%fZ','now'));
