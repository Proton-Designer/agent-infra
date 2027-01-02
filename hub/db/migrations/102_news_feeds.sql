-- Item 38: three feeds instead of one list. The stored keys stay: 'new' = advancements, 'talk' = hype, 'quiet' = quiet signal.
ALTER TABLE news_items ADD COLUMN about TEXT NOT NULL DEFAULT '';  -- the first words of the source's own summary, for the choice
ALTER TABLE news_picks ADD COLUMN claim TEXT CHECK (claim IN ('confirmed','reported','speculation'));  -- quiet signal only
ALTER TABLE news_picks ADD COLUMN how TEXT NOT NULL DEFAULT '';  -- what it was chosen by: who says it, how much attention it had then
