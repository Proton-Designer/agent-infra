-- NIGHT-3, item 11: a correction can also say "do not show these" (skip) or "never skip these" (keep). Only adds.
ALTER TABLE sort_examples ADD COLUMN verdict TEXT CHECK (verdict IN ('skip','keep'));
CREATE INDEX sort_examples_result ON sort_examples(result_id, active);
CREATE INDEX sort_results_sender ON sort_results(source_id, sender, sorted_at);
CREATE INDEX sort_results_project ON sort_results(project_id, landed);
