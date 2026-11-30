-- PIPELINE-DERIVE step 2: a verdict is about one commit. One row per card+sha: sha '' is the card's current state (the named
-- reviewer and the latest verdict, as before); a row with a sha is what was said about that commit, kept.
DROP TRIGGER card_reviews_new_hand_in;
CREATE TABLE card_reviews_per_sha (
  task_id TEXT NOT NULL,
  sha TEXT NOT NULL DEFAULT '',
  reviewer_id TEXT NOT NULL,
  requested_at TEXT NOT NULL,
  verdict TEXT CHECK (verdict IS NULL OR verdict IN ('APPROVE','CHANGES')),
  verdict_by TEXT,
  verdict_at TEXT,
  PRIMARY KEY (task_id, sha)
);
INSERT INTO card_reviews_per_sha(task_id, sha, reviewer_id, requested_at, verdict, verdict_by, verdict_at)
  SELECT task_id, '', reviewer_id, requested_at, verdict, verdict_by, verdict_at FROM card_reviews;
DROP TABLE card_reviews;
ALTER TABLE card_reviews_per_sha RENAME TO card_reviews;
CREATE INDEX card_reviews_waiting ON card_reviews(reviewer_id) WHERE verdict IS NULL;
-- a new hand-in (by any path) is a new thing to review: the card's current verdict is not about it
CREATE TRIGGER card_reviews_new_hand_in AFTER UPDATE OF state ON tasks
WHEN NEW.state = 'review' AND OLD.state != 'review'
BEGIN
  UPDATE card_reviews SET verdict=NULL, verdict_by=NULL, verdict_at=NULL WHERE task_id = NEW.message_id AND sha = '';
END;
