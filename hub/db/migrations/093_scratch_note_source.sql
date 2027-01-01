-- WIDGET-ACCESS part 2: a note a connector put on the scratch pad says so: its agent id here; '' = Ayman's own words. Such a note
-- is stored held and goes nowhere until Ayman presses Send. Only adds a column.
ALTER TABLE scratch_notes ADD COLUMN source TEXT NOT NULL DEFAULT '';
