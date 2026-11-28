-- R8: a rule can be for one role in one team (scope_kind 'team_role', scope_id '<team_id>:<role_key>').
-- SQLite cannot alter a CHECK, so the table is rebuilt; nothing references it.
CREATE TABLE rules_new (
  id TEXT PRIMARY KEY,
  ruleset_id TEXT NOT NULL REFERENCES rulesets(id) ON DELETE CASCADE,
  scope_kind TEXT NOT NULL CHECK (scope_kind IN ('all','platform','team','role','team_role','agent')),
  scope_id TEXT NOT NULL DEFAULT '',
  rule_key TEXT NOT NULL,
  value TEXT NOT NULL,                         -- JSON
  locked INTEGER NOT NULL DEFAULT 0,
  conditions TEXT NOT NULL DEFAULT '{}',       -- JSON {repo?, machine?}
  note TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
INSERT INTO rules_new SELECT id, ruleset_id, scope_kind, scope_id, rule_key, value, locked, conditions, note, created_at, updated_at FROM rules;
DROP TABLE rules;
ALTER TABLE rules_new RENAME TO rules;
CREATE UNIQUE INDEX idx_rules_one ON rules(ruleset_id, scope_kind, scope_id, rule_key, conditions);
