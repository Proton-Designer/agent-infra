-- PLAN-METER: plan usage is per account (a label the reporting client sends; "main" when none), kept as a thin series so the
-- week can be drawn. Percentages and times only.
ALTER TABLE agent_usage ADD COLUMN account TEXT NOT NULL DEFAULT 'main';
-- one row per account and 5-minute bucket (the newest reading in it), pruned after 30 days
CREATE TABLE plan_readings (
  account TEXT NOT NULL,
  bucket TEXT NOT NULL,
  at TEXT NOT NULL,
  five_hour_pct REAL,
  seven_day_pct REAL,
  seven_day_resets_at TEXT,
  PRIMARY KEY (account, bucket)
);
CREATE INDEX plan_readings_at ON plan_readings(at);
-- the last KNOWN state said in #ops, so a change is said once
CREATE TABLE plan_state (
  account TEXT PRIMARY KEY,
  state TEXT NOT NULL,
  changed_at TEXT NOT NULL
);
