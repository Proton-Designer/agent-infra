# Lessons from reviews

`scripts/lessons.py` (by hand, about once a week) prints how many cards each team got through their first review, now and the week
before, and writes what was sent back to `lessons/<date>.md` in the data folder (`~/Library/Application Support/agent-infra/`).

For each send-back that could happen again, keep the strongest form that fits: a test or lint rule, then a hook, then a hub rule,
then a line in a role or lane file. Most need nothing. Change one thing at a time, and watch the first-pass share: it is a trend,
not proof, because the work differs from week to week.

It reads the hub database only, changes nothing on the hub, calls no model and uses no plan. The file holds card titles and
reviewers' words: never put it in a repository.

## What comes back gets a card

A CHANGES names its kind: `kind: <word>` in the review file (`hub-card verdict` lists the words when it is missing). Without one the
verdict goes through all the same and is counted as not named. On Mondays from 06:00 a kind seen on two or more cards in 14 days
becomes a card for the lead, at most 3 a week, with the cards, the commits that were sent back and the command that closes it.
`other` never does. Beside the kind a CHANGES may name `check: <at most 12 words>`, the check that would have caught it; it is
kept and `scripts/lessons.py` lists each with its cards. No card is made from those words. Only cards of the teams in `HUB_LESSON_TEAMS` count. `HUB_LESSON_CARDS=on` makes the cards; empty is practice:
the System page says "would open: ...".

## A lesson is closed by a check that was seen to fail

    uv run python scripts/lesson_check.py --test tests/x.py::name --bad <sent-back commit> --good <mended commit>

It ends with 0 only when today's test fails on its assertion on the sent-back commit (an import error does not count), passes on
the mended one, and is marked `guard` so that `make handin` runs it. Put the command on the card as its `done_when`. A lesson no
test can express is closed by the lead with a reason.

`tests/test_alarms_do_not_repeat.py` is such a check: every function that puts a line before the owner stands in one of its three
tables. A new one goes into `TABLE` with a drive (what its state looks like when good and bad), or into `EXEMPT` with a reason.
`REPEATS` lists those that were seen to say the same thing again and still do.
