-- TASK-228: a send may carry the caller's own id, so a retry after a dropped connection returns the first message instead of posting a
-- second one. Kept 24 h (purged on write). The row is written in the message's own transaction.
CREATE TABLE client_msgs (
  sender_id TEXT NOT NULL,
  client_msg_id TEXT NOT NULL,
  message_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  hop INTEGER NOT NULL,
  room_id TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (sender_id, client_msg_id)
);
CREATE INDEX client_msgs_age ON client_msgs(created_at);
