-- ROOM-RING-BUNDLE (Ayman, 2026-12-28): duet-persona and malachi collect room messages for 300 s after a ring; everyone else the
-- default 120 s. A value set since is kept.
INSERT OR IGNORE INTO hub_state(key, value, updated_at, updated_by)
VALUES ('ring_bundle_s:duet-persona', '300', strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), 'migration'),
       ('ring_bundle_s:malachi', '300', strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), 'migration');

-- `now` on a send: this room message is not collected into a bundle (0 once the sender's hourly allowance is used up).
ALTER TABLE messages ADD COLUMN ring_now INTEGER NOT NULL DEFAULT 0;
