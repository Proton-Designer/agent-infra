# The weekly drill

Every row of the break-it drill, on its own copy, once a week, at night. It ships off.

## What it costs
| | |
|---|---|
| Time | about 5 minutes a row, on average; some take 20. A row is stopped after an hour; `day-google-away` may take 1 h 50 and opens its round. A round of about 100 rows is about 8 hours: two nights |
| Memory | a few hundred MB while a row runs (216 MB resident in the row that was measured, with its own Neo4j); nothing between rows |
| Disk | up to about 250 MB while a row runs. A run in which every row ends as it should removes its own folder, by hand too (`--keep` keeps it); any other keeps it (1 to 250 MB, over 1 GB for a row that builds a Python folder) under `~/.local/state/agent-infra-drill/` |
| The drill queue | it holds the one drill slot while a row runs, and is in the queue like any other job between rows |

## What it does
- 00:30 every night: goes on with the week's round. A round is every row once; the next begins a week after the last began.
- No row starts before midnight or after 04:00 (the self-test and the daily numbers run at about 04:40), or while the Mini is tight: short of memory, under 20 GB of disk free, a release
  or a full check at work. A row under way is stopped when that happens and is the first of the next night. A row stopped three
  times, or that cannot be run twice, is left out of the round and noted.
- `DRILL_WEEK_MIN_FREE_GB` changes the 20 GB line for a run by hand.
- Every row that does not end as it should (a `planted-` row should be red) is a line in `run/incidents.jsonl`.
- The table: `<data>/run/drill-week/<date>/table.md`, with `rows.jsonl` beside it.
- The nightly self-test has one line, `drill-week`, while it is on: FAIL when a row is not as it should be, or the round has not
  got on for three nights.
- It only starts the drill. The drill touches only its copy: own ports, own launchd labels, own tmux server.

`<data>` is `~/Library/Application Support/agent-infra`.

## Install, watch, switch on, off
From the deploy checkout:

```
integrations/launchd/install-drill-week.sh --load                              # off: the job runs and does nothing
touch "$HOME/Library/Application Support/agent-infra/run/drill-week.on"        # on
.venv/bin/python -m scripts.breakit.weekly --any-time                          # to watch a run by day (needs the switch)
.venv/bin/python -m scripts.breakit.weekly show                                # where the round stands
```

Off: remove `drill-week.on`. A run that is under way ends after its row. Stopping its job in the queue does not end the round:
that row counts as no result and is tried again. Take the job away:
`integrations/launchd/install-drill-week.sh --uninstall`.

`.venv/bin/python -m scripts.breakit down` ends whatever an earlier run of the copy left at work.
