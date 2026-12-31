-- NIGHT-12: a wait on a card may end when that card is LIVE, not only when it is marked complete.
ALTER TABLE task_blockers ADD COLUMN until_live INTEGER NOT NULL DEFAULT 0 CHECK (until_live IN (0,1));
