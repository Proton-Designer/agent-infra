-- PIPELINE-TRUTH C: the review lives on the work card. One row per card: who is asked, and the verdict on what is handed in now.
CREATE TABLE card_reviews (
  task_id TEXT PRIMARY KEY,
  reviewer_id TEXT NOT NULL,
  requested_at TEXT NOT NULL,
  verdict TEXT CHECK (verdict IS NULL OR verdict IN ('APPROVE','CHANGES')),
  verdict_by TEXT,
  verdict_at TEXT
);
CREATE INDEX card_reviews_waiting ON card_reviews(reviewer_id) WHERE verdict IS NULL;
-- a new hand-in (by any path) is a new thing to review: the old verdict is not about it
CREATE TRIGGER card_reviews_new_hand_in AFTER UPDATE OF state ON tasks
WHEN NEW.state = 'review' AND OLD.state != 'review'
BEGIN
  UPDATE card_reviews SET verdict=NULL, verdict_by=NULL, verdict_at=NULL WHERE task_id = NEW.message_id;
END;
