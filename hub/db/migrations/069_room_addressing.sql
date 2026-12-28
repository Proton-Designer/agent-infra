-- ROOM-ADDRESSING: who a message is copied to for their information (never rung), and whether it was an @everyone post
-- (hub-set; its mentions already list every member it reached). hub_state room_addressing_mode: off|shadow|on.
ALTER TABLE messages ADD COLUMN cc TEXT;
ALTER TABLE messages ADD COLUMN everyone INTEGER NOT NULL DEFAULT 0;
