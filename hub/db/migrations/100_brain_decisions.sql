-- Item 15, piece 2: what the librarian did with a finished card's decisions. Ids and one word; never any text.
CREATE TABLE brain_decisions (
  task_id TEXT PRIMARY KEY REFERENCES tasks(message_id) ON DELETE CASCADE,
  state TEXT NOT NULL CHECK (state IN ('added','updated','ignored','unclear')),
  note_id TEXT,
  at TEXT NOT NULL
);
