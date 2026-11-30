-- PIPELINE-DERIVE: the tip a commit hook (or a rebase) put there. A branch bound before its first commit has none: its tip is
-- someone else's work. Of the rows already there: a finished card's tip is its work (a person closed it on that); an open
-- card's only where a hook reported that commit (only a hook sends a patch id), else it waits for the next commit.
ALTER TABLE card_branches ADD COLUMN worked_tip TEXT NOT NULL DEFAULT '';
UPDATE card_branches SET worked_tip = tip WHERE EXISTS (
  SELECT 1 FROM tasks t WHERE t.message_id = card_branches.task_id AND t.state = 'completed')
OR EXISTS (
  SELECT 1 FROM card_commits c WHERE c.sha = card_branches.tip AND c.task_id = card_branches.task_id AND c.patch_id != '');
