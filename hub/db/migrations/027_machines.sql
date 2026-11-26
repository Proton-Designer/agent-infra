-- TASK-203: the latest health report of each machine (one row per host, overwritten every 30 s by that host's supervisor). `metrics` is
-- a small validated JSON object of numbers and short process names (hub/machines/service.py); no history is kept.
CREATE TABLE machines (
  host TEXT PRIMARY KEY,
  last_report_at TEXT NOT NULL,
  metrics TEXT NOT NULL
);
