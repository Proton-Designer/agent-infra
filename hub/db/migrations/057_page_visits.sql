-- NEW-SINCE: when the owner last came to a console page, so it can say what changed since. `since` is the visit before this one
-- (NULL at the first), `seen_at` the latest page load.
CREATE TABLE page_visits (
  agent_id TEXT NOT NULL,
  page TEXT NOT NULL,
  since TEXT,
  seen_at TEXT NOT NULL,
  PRIMARY KEY (agent_id, page)
);
