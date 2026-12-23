-- TEAM-WAKE-FROM-START: how many times a doorbell was typed for what is still unread (a "rung" is proven only by a read)
ALTER TABLE ladder_doorbells ADD COLUMN rings INTEGER NOT NULL DEFAULT 0;
