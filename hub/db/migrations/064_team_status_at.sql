-- CARD-TRUTH C6: when a team last CHANGED STATUS (its last run ended / it was stopped), not when its row was last edited:
-- `updated_at` moves with every rename or model change, so a stopped team that was merely edited would never reach the 7-day hold.
-- A trigger keeps it for every writer; stopped -> archived does not restart the clock (the team has not run in between).
ALTER TABLE teams ADD COLUMN status_at TEXT;
UPDATE teams SET status_at = updated_at;
CREATE TRIGGER teams_status_at AFTER UPDATE OF status ON teams
WHEN OLD.status IS NOT NEW.status AND NOT (OLD.status IN ('stopped','archived') AND NEW.status IN ('stopped','archived'))
BEGIN
  UPDATE teams SET status_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id = NEW.id;
END;
