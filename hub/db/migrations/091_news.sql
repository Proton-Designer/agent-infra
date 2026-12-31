-- NIGHT-5, item 38: AI news from public feeds, and the few of a day that are shown on Home. Only adds tables.
CREATE TABLE news_items (
  id TEXT PRIMARY KEY,                 -- made of the link, so one story is stored once
  source TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('lab','press','talk','quiet')),
  title TEXT NOT NULL CHECK (length(title) <= 200),
  link TEXT NOT NULL CHECK (length(link) <= 500),
  points INTEGER NOT NULL DEFAULT 0,   -- how much attention it had when last seen
  at TEXT NOT NULL,                    -- when it came out
  seen_at TEXT NOT NULL,
  old INTEGER NOT NULL DEFAULT 0 CHECK (old IN (0,1))  -- was there before we first looked: never news
);
CREATE INDEX news_items_at ON news_items(at);

CREATE TABLE news_picks (
  item_id TEXT PRIMARY KEY REFERENCES news_items(id) ON DELETE CASCADE,
  day TEXT NOT NULL,                   -- a date in the hub's zone
  section TEXT NOT NULL CHECK (section IN ('new','talk','quiet')),
  position INTEGER NOT NULL,
  line TEXT NOT NULL CHECK (length(line) <= 220),
  why TEXT NOT NULL DEFAULT '' CHECK (length(why) <= 160),
  mark TEXT CHECK (mark IN ('more','less'))  -- Ayman's word on it, shown to the next choice
);
CREATE INDEX news_picks_day ON news_picks(day, section, position);
