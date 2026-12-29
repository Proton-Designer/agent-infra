-- A second reviewer on a card. card_reviews keeps meaning what it always did, the card's reviewer: its key allows one verdict per card
-- and commit, and the code before this one writes by that key. The second one's answers are the same rows in a table of their own, so
-- that code runs on this database as before and sees a card with one reviewer.
CREATE TABLE card_second_reviews (
  task_id TEXT NOT NULL,
  sha TEXT NOT NULL DEFAULT '',
  reviewer_id TEXT NOT NULL,
  requested_at TEXT NOT NULL,
  verdict TEXT CHECK (verdict IS NULL OR verdict IN ('APPROVE','CHANGES')),
  verdict_by TEXT,
  verdict_at TEXT,
  named_by TEXT NOT NULL DEFAULT '',  -- who asked for the second one and may take it back; '' = whoever has or had the card
  PRIMARY KEY (task_id, sha)
);
CREATE INDEX card_second_reviews_waiting ON card_second_reviews(reviewer_id) WHERE verdict IS NULL;
-- a new hand-in (by any path) is a new thing to review, for both
CREATE TRIGGER card_second_reviews_new_hand_in AFTER UPDATE OF state ON tasks
WHEN NEW.state = 'review' AND OLD.state != 'review'
BEGIN
  UPDATE card_second_reviews SET verdict=NULL, verdict_by=NULL, verdict_at=NULL WHERE task_id = NEW.message_id AND sha = '';
END;
-- nobody reviews their own card: whoever takes it over, by any path, no longer reviews it (their verdict would be refused, and the card
-- would wait for it for ever)
CREATE TRIGGER card_reviews_not_the_holder AFTER UPDATE OF assignee_id ON tasks
WHEN NEW.assignee_id IS NOT NULL
BEGIN
  DELETE FROM card_reviews WHERE task_id = NEW.message_id AND reviewer_id = NEW.assignee_id;
  DELETE FROM card_second_reviews WHERE task_id = NEW.message_id AND reviewer_id = NEW.assignee_id;
  UPDATE card_second_reviews SET named_by = '' WHERE task_id = NEW.message_id AND named_by = NEW.assignee_id;
END;
-- what every question about "the card's reviews" reads. seat 1 = the card's reviewer, 2 = the second one
CREATE VIEW both_card_reviews AS
  SELECT 1 AS seat, task_id, sha, reviewer_id, requested_at, verdict, verdict_by, verdict_at, '' AS named_by FROM card_reviews
  UNION ALL
  SELECT 2, task_id, sha, reviewer_id, requested_at, verdict, verdict_by, verdict_at, named_by FROM card_second_reviews;
