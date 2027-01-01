# Lessons from reviews

`scripts/lessons.py` (by hand, about once a week) prints how many cards each team got through their first review, now and the week
before, and writes what was sent back to `lessons/<date>.md` in the data folder (`~/Library/Application Support/agent-infra/`).

For each send-back that could happen again, keep the strongest form that fits: a test or lint rule, then a hook, then a hub rule,
then a line in a role or lane file. Most need nothing. Change one thing at a time, and watch the first-pass share: it is a trend,
not proof, because the work differs from week to week.

It reads the hub database only, changes nothing on the hub, calls no model and uses no plan. The file holds card titles and
reviewers' words: never put it in a repository.
