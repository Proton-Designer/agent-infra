# What the Board needs on the Mini
One section per part, filled in by the part's branch. The lead does these steps; steps marked **Ayman** need Ayman. Everything is off until it is switched on here.
No part needs a new program or LaunchAgent unless its section says so. `DB` below is `$HOME/Library/Application Support/agent-infra/hub/hub.db`; the proof commands only read.

A switch in `hub_state` works without a restart and wins over the setting:
```sh
sqlite3 "$DB" "INSERT INTO hub_state(key,value,updated_at,updated_by) VALUES ('board_mode','shadow',strftime('%Y-%m-%dT%H:%M:%fZ','now'),'ayman') ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at"
```

## A: who owns what
Not handed in yet.

## B: Home and projects
Not handed in yet.

## C: sources
Not handed in yet.

## D: the sorter
Not handed in yet.

## E: iMessage
Not handed in yet.

## F: the trial
Not handed in yet.
