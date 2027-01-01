-- Phase 7: what repeats opens a card (hub/machines/incidents.py). One row per fault that has one: open while closed_at is NULL;
-- task_id NULL = practice ("would open"), no card. After a card is closed only what happens after that counts.
CREATE TABLE incident_cards (
  key TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  task_id TEXT,
  opened_at TEXT NOT NULL,
  closed_at TEXT
);
