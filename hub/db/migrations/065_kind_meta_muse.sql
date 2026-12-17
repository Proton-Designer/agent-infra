-- MUSE-HUB: a new agent kind, `meta_muse` (Meta's cloud agent, "Halford"). agents.kind is a CHECK in 001_init and 30 tables reference
-- agents, so a table rebuild is not safe here: this edits the CHECK text in place (SQLite's documented writable_schema route for a
-- constraint-only change; no column, row or index changes) and RESET makes the open connection re-read the schema.
PRAGMA writable_schema=ON;
UPDATE sqlite_master SET sql = replace(sql, '''perplexity'',', '''perplexity'',''meta_muse'',')
 WHERE type = 'table' AND name = 'agents' AND sql NOT LIKE '%''meta_muse''%';
PRAGMA writable_schema=RESET;
