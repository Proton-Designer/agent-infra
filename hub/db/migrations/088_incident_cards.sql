-- Phase 7: what repeats opens a card (hub/machines/incidents.py). One row per fault that has one: open while closed_at is NULL;
-- task_id NULL = practice ("would open"), no card. After a card is closed only what happens after that counts.
CREATE TABLE incident_cards (
  key TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  task_id TEXT,
  opened_at TEXT NOT NULL,
  closed_at TEXT
);

-- Parked: a self-test line that is known to be red and that nobody has to act on for now. One row per line, with the reason and
-- the day; an "until" day ends it. The posted line says PARKED for it, and no card is opened.
INSERT OR IGNORE INTO hub_state(key, value, updated_at)
  VALUES ('parked:redteam-due', '{"reason": "security work comes later (decided by the owner)", "since": "2027-01-01"}',
          strftime('%Y-%m-%dT%H:%M:%fZ', 'now'));
