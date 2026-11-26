-- TASK-244: the attention dispatcher. One row per thing meant for Ayman that could interrupt him: the class its code path gave
-- it (never read from a message), the subject it dedupes on, and what happened. `seq` = the message it is about.
-- state: new (not judged yet) | pushed | queued (quiet hours) | digest (not worth a push) | held (over budget) | repeat
CREATE TABLE attention_items (
  seq INTEGER PRIMARY KEY,
  cls TEXT NOT NULL CHECK (cls IN ('interrupt','decision','question','report','activity')),
  subject_key TEXT NOT NULL,
  deadline TEXT,
  created_at TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'new' CHECK (state IN ('new','pushed','queued','digest','held','repeat')),
  judged_at TEXT,
  pushed_at TEXT,
  due_at TEXT,
  repeats INTEGER NOT NULL DEFAULT 0,
  ring INTEGER NOT NULL DEFAULT 0,  -- a question that waits on him now: it may push without a deadline
  source TEXT  -- the agent whose action raised it (NULL = the hub): one agent's share of the day is limited
);
CREATE INDEX attention_subject ON attention_items(subject_key, created_at);
CREATE INDEX attention_source ON attention_items(source, pushed_at) WHERE source IS NOT NULL;
CREATE INDEX attention_queued ON attention_items(due_at) WHERE state='queued';
